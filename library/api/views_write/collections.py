from django.db import transaction
from django.db.models import Count

from ...models import CollectionItem, MaterialCollection
from ...permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_collection,
    managed_group_id_set,
    token_allowed_group_id_set,
)
from ...services.audit import audit_agent_api
from ...services.material_ops import (
    BulkOrganizeNotFoundError,
    BulkOrganizeValidationError,
    upsert_collection_item,
)
from ...services.validation import COLLECTION_CURATOR_NOTE_MAX_LENGTH, strip_nul
from ..auth import (
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_json_body,
)
from ..serializers import serialize_collection_summary, serialize_material_summary
from ._common import _parse_int_list, _parse_int_value, _pkg_attr, _user_access_sets


def _can_manage_collection_with_token(user, collection: MaterialCollection, *, token=None) -> bool:
    if not can_manage_collection(user, collection):
        return False
    if token is not None and token.is_group_scoped:
        group_ids = set(collection.groups.filter(is_active=True).values_list("pk", flat=True))
        if not group_ids:
            return False
        allowed_ids = token_allowed_group_id_set(user, token)
        if not group_ids.issubset(allowed_ids):
            return False
    return True


def _serialize_collection_payload(collection: MaterialCollection, *, item_count: int = 0) -> dict:
    payload = serialize_collection_summary(collection)
    payload["description"] = collection.description or ""
    payload["group_ids"] = sorted(collection.groups.filter(is_active=True).values_list("pk", flat=True))
    payload["is_personal"] = not bool(payload["group_ids"])
    payload["created_by_id"] = collection.created_by_id
    payload["item_count"] = item_count
    payload["updated_at"] = collection.updated_at.isoformat() if collection.updated_at else None
    return payload


def _collections_list_view(request):
    user = request.agent_user
    token = request.agent_token
    accessible_cols_qs = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token)
        .prefetch_related("groups")
        .order_by("name", "pk")
    )
    collections = list(accessible_cols_qs)
    accessible_mats_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    counts = dict(
        CollectionItem.objects.filter(collection__in=collections, material__in=accessible_mats_qs)
        .values("collection_id")
        .annotate(cnt=Count("pk"))
        .values_list("collection_id", "cnt")
    )
    return api_json_response(
        {"items": [_serialize_collection_payload(col, item_count=counts.get(col.pk, 0)) for col in collections]}
    )


def _collections_create_view(request):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_name = payload.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return api_error("VALIDATION_ERROR", "Collection name is required.", details={"field": "name"})
    cleaned_name = raw_name.strip()
    if len(cleaned_name) > 160:
        return api_error(
            "VALIDATION_ERROR",
            "Collection name exceeds 160 characters.",
            details={"field": "name", "max_length": 160},
        )

    raw_desc = payload.get("description", "")
    if raw_desc is None:
        raw_desc = ""
    if not isinstance(raw_desc, str):
        return api_error("VALIDATION_ERROR", "description must be a string.", details={"field": "description"})
    cleaned_desc = raw_desc.strip()
    if len(cleaned_desc) > 500:
        return api_error(
            "VALIDATION_ERROR",
            "description exceeds 500 characters.",
            details={"field": "description", "max_length": 500},
        )

    group_ids: list[int] = []
    if "group_ids" in payload and payload["group_ids"] is not None:
        group_ids, err = _parse_int_list(payload["group_ids"], field_name="group_ids")
        if err is not None:
            return err

    if token is not None and token.is_group_scoped and not group_ids:
        return api_error(
            "PERMISSION_DENIED",
            "Group-scoped API tokens cannot create personal collections without group_ids.",
            status=403,
        )

    selected_groups = []
    if group_ids:
        accessible_grp_qs = _pkg_attr("accessible_groups", accessible_groups)(user, token=token)
        found_groups = list(accessible_grp_qs.filter(pk__in=group_ids).order_by("pk"))
        if len(found_groups) != len(set(group_ids)):
            return api_error("NOT_FOUND", "One or more project groups were not found.", status=404)
        managed_ids = managed_group_id_set(user, token=token)
        if managed_ids is not None:
            for grp in found_groups:
                if grp.pk not in managed_ids:
                    return api_error(
                        "PERMISSION_DENIED",
                        f"You must manage group {grp.pk} to create a shared collection for it.",
                        status=403,
                    )
        selected_groups = found_groups

    with transaction.atomic():
        collection = MaterialCollection.objects.create(
            name=cleaned_name,
            description=cleaned_desc,
            created_by=user,
            is_active=True,
        )
        if selected_groups:
            collection.groups.set(selected_groups)
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "collection.create",
            collection,
            details={"collection_id": collection.pk, "group_ids": [g.pk for g in selected_groups]},
        )

    collection.refresh_from_db()
    return api_json_response(_serialize_collection_payload(collection, item_count=0), status=201)


def _collection_detail_get_view(request, collection_id: int):
    user = request.agent_user
    token = request.agent_token
    collection = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token)
        .prefetch_related("groups")
        .filter(pk=collection_id)
        .first()
    )
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)

    accessible_mats_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    items_qs = (
        CollectionItem.objects.filter(collection=collection, material__in=accessible_mats_qs)
        .select_related(
            "material",
            "material__folder",
            "material__folder__group",
            "material__category",
            "material__uploaded_by",
            "material__current_version",
            "material__publication",
            "material__publication__journal",
        )
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups", "material__collections")
        .order_by("position", "added_at", "pk")
    )
    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    serialized_items = []
    for item in items_qs:
        mat = item.material
        mat_summary = serialize_material_summary(
            mat,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            extra_fields={
                "has_file": mat.current_version_id is not None,
                "lifecycle_status": mat.lifecycle_status,
                "is_locked": bool(mat.is_locked),
            },
        )
        serialized_items.append(
            {
                "material_id": item.material_id,
                "position": item.position,
                "curator_note": item.curator_note or "",
                "added_by_id": item.added_by_id,
                "added_at": item.added_at.isoformat() if item.added_at else None,
                "material": mat_summary,
            }
        )

    result = _serialize_collection_payload(collection, item_count=len(serialized_items))
    result["can_manage"] = _can_manage_collection_with_token(user, collection, token=token)
    result["items"] = serialized_items
    return api_json_response(result)


def _collection_detail_update_view(request, collection_id: int):
    user = request.agent_user
    token = request.agent_token
    collection = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token)
        .prefetch_related("groups")
        .filter(pk=collection_id)
        .first()
    )
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)
    if not _can_manage_collection_with_token(user, collection, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to update this collection.", status=403)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    if "expected_updated_at" in payload and payload["expected_updated_at"] is not None:
        matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), collection.updated_at)
        if not matched:
            return optimistic_lock_error(
                payload.get("expected_updated_at"),
                collection.updated_at,
                latest_snapshot=_serialize_collection_payload(collection),
                reason=reason,
            )

    update_fields: list[str] = []
    if "name" in payload:
        raw_name = payload.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return api_error("VALIDATION_ERROR", "Collection name cannot be empty.", details={"field": "name"})
        cleaned_name = raw_name.strip()
        if len(cleaned_name) > 160:
            return api_error(
                "VALIDATION_ERROR",
                "Collection name exceeds 160 characters.",
                details={"field": "name", "max_length": 160},
            )
        collection.name = cleaned_name
        update_fields.append("name")

    if "description" in payload:
        raw_desc = payload.get("description")
        if raw_desc is None:
            raw_desc = ""
        if not isinstance(raw_desc, str):
            return api_error("VALIDATION_ERROR", "description must be a string.", details={"field": "description"})
        cleaned_desc = raw_desc.strip()
        if len(cleaned_desc) > 500:
            return api_error(
                "VALIDATION_ERROR",
                "description exceeds 500 characters.",
                details={"field": "description", "max_length": 500},
            )
        collection.description = cleaned_desc
        update_fields.append("description")

    if not update_fields:
        return api_error("VALIDATION_ERROR", "No updatable fields provided.")

    with transaction.atomic():
        locked_col = MaterialCollection.objects.select_for_update().get(pk=collection.pk)
        for field in update_fields:
            setattr(locked_col, field, getattr(collection, field))
        locked_col.save(update_fields=[*update_fields, "updated_at"])
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "collection.update",
            locked_col,
            details={"fields": update_fields},
        )

    accessible_mats_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    item_count = CollectionItem.objects.filter(collection=locked_col, material__in=accessible_mats_qs).count()
    return api_json_response(_serialize_collection_payload(locked_col, item_count=item_count))


def _collection_detail_delete_view(request, collection_id: int):
    user = request.agent_user
    token = request.agent_token
    collection = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token)
        .prefetch_related("groups")
        .filter(pk=collection_id)
        .first()
    )
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)
    if not _can_manage_collection_with_token(user, collection, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to delete this collection.", status=403)

    with transaction.atomic():
        locked_col = MaterialCollection.objects.select_for_update().get(pk=collection.pk)
        locked_col.is_active = False
        locked_col.save(update_fields=["is_active", "updated_at"])
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "collection.delete",
            locked_col,
            details={"collection_id": locked_col.pk},
        )

    return api_json_response({"deleted": True, "id": collection_id})


def _collection_items_mutate_view(request, collection_id: int):
    user = request.agent_user
    token = request.agent_token
    collection = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token)
        .prefetch_related("groups")
        .filter(pk=collection_id)
        .first()
    )
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)
    if not _can_manage_collection_with_token(user, collection, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to modify collection items.", status=403)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    if "ordered_material_ids" in payload:
        ordered_ids, err = _parse_int_list(payload["ordered_material_ids"], field_name="ordered_material_ids")
        if err is not None:
            return err
        accessible_mats_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        with transaction.atomic():
            existing_items = {
                item.material_id: item
                for item in CollectionItem.objects.select_for_update().filter(
                    collection=collection,
                    material__in=accessible_mats_qs,
                )
            }
            unknown_ids = [mid for mid in ordered_ids if mid not in existing_items]
            if unknown_ids:
                return api_error(
                    "VALIDATION_ERROR",
                    "ordered_material_ids contains materials not in this collection.",
                    details={"field": "ordered_material_ids", "unknown_ids": unknown_ids},
                )
            updated_rows = []
            seen_ids: set[int] = set()
            pos = 0
            for mid in ordered_ids:
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                row = existing_items[mid]
                if row.position != pos:
                    row.position = pos
                    updated_rows.append(row)
                pos += 1
            # Keep any remaining collection items ordered after explicitly specified IDs
            for row in sorted(existing_items.values(), key=lambda r: (r.position, r.pk)):
                if row.material_id not in seen_ids:
                    if row.position != pos:
                        row.position = pos
                        updated_rows.append(row)
                    pos += 1
            if updated_rows:
                CollectionItem.objects.bulk_update(updated_rows, ["position"])
            collection.save(update_fields=["updated_at"])
            _pkg_attr("audit_agent_api", audit_agent_api)(
                request,
                "collection.items.reorder",
                collection,
                details={"collection_id": collection.pk, "ordered_material_ids": ordered_ids},
            )
        return api_json_response({"collection_id": collection.pk, "reordered_count": len(existing_items)})

    material_id, err = _parse_int_value(payload.get("material_id"), field_name="material_id")
    if err is not None:
        return err
    material = _pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    position = None
    if "position" in payload and payload["position"] is not None:
        position, err = _parse_int_value(payload["position"], field_name="position")
        if err is not None:
            return err
        if position < 0:
            return api_error("VALIDATION_ERROR", "position must be non-negative.", details={"field": "position"})

    curator_note = None
    if "curator_note" in payload:
        raw_note = payload.get("curator_note")
        if raw_note is None:
            curator_note = ""
        elif not isinstance(raw_note, str):
            return api_error("VALIDATION_ERROR", "curator_note must be a string.", details={"field": "curator_note"})
        else:
            cleaned_note = strip_nul(raw_note).strip()
            if len(cleaned_note) > COLLECTION_CURATOR_NOTE_MAX_LENGTH:
                return api_error(
                    "VALIDATION_ERROR",
                    f"curator_note exceeds {COLLECTION_CURATOR_NOTE_MAX_LENGTH} characters.",
                    details={"field": "curator_note", "max_length": COLLECTION_CURATOR_NOTE_MAX_LENGTH},
                )
            curator_note = cleaned_note

    try:
        with transaction.atomic():
            item = upsert_collection_item(
                collection,
                material,
                added_by=user,
                position=position,
                curator_note=curator_note,
            )
            collection.save(update_fields=["updated_at"])
            _pkg_attr("audit_agent_api", audit_agent_api)(
                request,
                "collection.item.upsert",
                collection,
                details={"collection_id": collection.pk, "material_id": material.pk, "position": item.position},
            )
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    return api_json_response(
        {
            "collection_id": collection.pk,
            "material_id": item.material_id,
            "position": item.position,
            "curator_note": item.curator_note or "",
            "added_by_id": item.added_by_id,
            "added_at": item.added_at.isoformat() if item.added_at else None,
        }
    )


def _collection_item_remove_view(request, collection_id: int, material_id: int):
    user = request.agent_user
    token = request.agent_token
    collection = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token)
        .prefetch_related("groups")
        .filter(pk=collection_id)
        .first()
    )
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)
    if not _can_manage_collection_with_token(user, collection, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to modify collection items.", status=403)

    accessible_mats_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    with transaction.atomic():
        item = (
            CollectionItem.objects.select_for_update()
            .filter(collection=collection, material_id=material_id, material__in=accessible_mats_qs)
            .first()
        )
        if item is None:
            return api_error("NOT_FOUND", "Collection item not found.", status=404)
        item.delete()
        collection.save(update_fields=["updated_at"])
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "collection.item.remove",
            collection,
            details={"collection_id": collection.pk, "material_id": material_id},
        )
    return api_json_response({"removed": True, "collection_id": collection.pk, "material_id": material_id})
