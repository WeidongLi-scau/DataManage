from ..models import Material, MaterialRelation, StarredMaterial
from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    is_restricted_security_role,
    is_unrestricted_staff,
    visible_material_collections,
    visible_material_groups,
)
from ..services.exports import (
    _split_authors,
    bibliography,
    format_citation_apa,
    format_citation_csljson,
    format_citation_gbt7714,
    format_citation_ieee,
    format_citation_ris,
)
from ..services.folders import folder_path
from ..services.preview import can_preview_version
from ..templatetags.library_extras import display_name, split_tags
from ..views._helpers import _version_token

MATERIAL_SUMMARY_FIELDS = frozenset(
    {
        "id",
        "title",
        "description",
        "record_type",
        "extra_metadata",
        "tags",
        "tags_raw",
        "document_date",
        "created_at",
        "updated_at",
        "version_token",
        "category",
        "category_id",
        "groups",
        "group_ids",
        "collections",
        "collection_ids",
        "folder_id",
        "folder",
        "folder_accessible",
        "uploaded_by",
        "current_version",
        "original_name",
        "extension",
        "processing_status",
        "starred",
        "publication",
        "snippet",
        "snippet_source",
    }
)

PUBLICATION_SUMMARY_FIELDS = MATERIAL_SUMMARY_FIELDS | frozenset({"citations"})
STARRED_SUMMARY_FIELDS = MATERIAL_SUMMARY_FIELDS | frozenset({"starred_at"})


class FieldsValidationError(ValueError):
    def __init__(self, invalid_fields: list[str], allowed_fields: frozenset[str]):
        self.invalid_fields = invalid_fields
        self.allowed_fields = sorted(allowed_fields)
        super().__init__(f"Unsupported fields requested: {', '.join(invalid_fields)}")


def parse_fields_param(raw_fields: str | None, *, allowed_fields: frozenset[str] = MATERIAL_SUMMARY_FIELDS):
    if raw_fields is None or not raw_fields.strip():
        return None
    tokens = [part.strip() for part in raw_fields.split(",")]
    if any(not token for token in tokens):
        raise FieldsValidationError(["<empty>"], allowed_fields)
    deduped = []
    seen = set()
    for token in tokens:
        if token not in seen:
            seen.add(token)
            deduped.append(token)
    invalid = [token for token in deduped if token not in allowed_fields]
    if invalid:
        raise FieldsValidationError(invalid, allowed_fields)
    return deduped


def iso_dt(dt) -> str | None:
    return dt.isoformat() if dt else None


def serialize_user_summary(user) -> dict | None:
    if user is None:
        return None
    return {
        "id": user.pk,
        "username": user.username,
        "display_name": display_name(user),
    }


def serialize_group_summary(group, *, role=None, can_create=None, can_manage_folders=None) -> dict:
    data = {
        "id": group.pk,
        "name": group.name,
        "is_public": bool(group.is_public),
        "description": group.description,
    }
    if role is not None:
        data["role"] = role
    if can_create is not None:
        data["can_create"] = bool(can_create)
    if can_manage_folders is not None:
        data["can_manage_folders"] = bool(can_manage_folders)
    return data


def serialize_collection_summary(collection, *, allowed_group_id_set=None) -> dict:
    data = {
        "id": collection.pk,
        "name": collection.name,
        "description": collection.description,
    }
    if allowed_group_id_set is not None or hasattr(collection, "_prefetched_objects_cache"):
        group_ids = [
            g.pk for g in collection.groups.all() if allowed_group_id_set is None or g.pk in allowed_group_id_set
        ]
        data["group_ids"] = sorted(group_ids)
    return data


def serialize_category_summary(category) -> dict | None:
    if category is None:
        return None
    return {
        "id": category.pk,
        "name": category.name,
        "sort_order": category.sort_order,
        "description": category.description,
    }


def serialize_journal_summary(journal) -> dict:
    return {
        "id": journal.pk,
        "name": journal.name,
        "abbreviation": journal.abbreviation,
    }


def serialize_journal_detail(journal) -> dict | None:
    if journal is None:
        return None
    return {
        "id": journal.pk,
        "name": journal.name,
        "normalized_name": journal.normalized_name,
        "abbreviation": journal.abbreviation,
        "aliases": list(journal.aliases or []),
        "cas_partition": journal.cas_partition,
        "is_top": bool(journal.is_top),
        "ccf_rank": journal.ccf_rank,
        "impact_factor": float(journal.impact_factor) if journal.impact_factor is not None else None,
        "issn": journal.issn,
        "ranking_source": journal.ranking_source,
        "ranking_updated_at": iso_dt(journal.ranking_updated_at),
        "is_active": bool(journal.is_active),
        "publication_count": int(getattr(journal, "publication_count", 0) or 0),
    }


def serialize_folder(folder, *, display_path=None, material_count=None, children=None) -> dict:
    data = {
        "id": folder.pk,
        "name": folder.name,
        "description": folder.description,
        "parent_id": folder.parent_id,
        "group_id": folder.group_id,
        "display_path": display_path if display_path is not None else getattr(folder, "display_path", folder.name),
        "updated_at": iso_dt(folder.updated_at),
        "version_token": _version_token(folder.updated_at),
    }
    if material_count is not None:
        data["material_count"] = material_count
    if children is not None:
        data["children"] = children
    return data


def serialize_version(version, *, current_version_id=None, include_created_by=True) -> dict | None:
    if version is None:
        return None
    data = {
        "id": version.pk,
        "version_number": version.version_number,
        "original_name": version.original_name,
        "extension": version.extension,
        "content_type": version.content_type,
        "file_size": version.file_size,
        "sha256": version.sha256,
        "status": version.status,
        "error_message": version.error_message,
        "can_preview": can_preview_version(version),
        "is_current": (version.pk == current_version_id) if current_version_id is not None else True,
        "created_at": iso_dt(version.created_at),
        "updated_at": iso_dt(version.updated_at),
    }
    if include_created_by:
        data["created_by"] = serialize_user_summary(version.created_by)
    return data


def serialize_publication(material) -> dict | None:
    if material.record_type != Material.RecordType.PUBLICATION:
        return None
    pub = getattr(material, "publication", None)
    if pub is None:
        return None
    return {
        "authors": pub.authors,
        "authors_list": _split_authors(pub.authors),
        "author_role": pub.author_role,
        "author_role_label": pub.author_role_label,
        "corresponding_authors": pub.corresponding_authors,
        "publication_date": pub.publication_date.isoformat() if pub.publication_date else None,
        "publication_year": pub.publication_year,
        "publication_month": pub.publication_month,
        "journal_id": pub.journal_id,
        "journal_name": pub.displayed_journal,
        "journal_abbreviation": pub.journal_abbreviation,
        "volume": pub.volume,
        "issue": pub.issue,
        "pages": pub.pages,
        "doi": pub.doi,
        "url": pub.url,
        "bibtex_raw": pub.bibtex_raw,
    }


def serialize_citations(material) -> dict:
    return {
        "bibtex": bibliography(material).strip(),
        "gbt7714": format_citation_gbt7714(material),
        "apa": format_citation_apa(material),
        "ieee": format_citation_ieee(material),
        "ris": format_citation_ris(material).strip(),
        "csljson": format_citation_csljson(material),
    }


def serialize_annotation(ann, *, user, token=None) -> dict:
    return {
        "id": ann.pk,
        "material_id": ann.material_id,
        "version_id": ann.version_id,
        "version_number": ann.version_number,
        "body": ann.body,
        "author": serialize_user_summary(ann.author),
        "edited_by": serialize_user_summary(ann.edited_by),
        "can_modify": bool(
            not is_restricted_security_role(user)
            and (is_unrestricted_staff(user, token=token) or ann.author_id == user.pk)
        ),
        "created_at": iso_dt(ann.created_at),
        "updated_at": iso_dt(ann.updated_at),
        "version_token": _version_token(ann.updated_at),
    }


def serialize_relation(rel, target, *, material_id: int, user, can_manage_source: bool) -> dict:
    direction = "outgoing" if rel.from_material_id == material_id else "incoming"
    can_delete = bool(rel.created_by_id == user.pk or can_manage_source)
    return {
        "id": rel.pk,
        "relation_type": rel.relation_type,
        "relation_label": rel.get_relation_type_display(),
        "direction": direction,
        "created_at": iso_dt(rel.created_at),
        "can_delete": can_delete,
        "target": {
            "id": target.pk,
            "title": target.title,
            "record_type": target.record_type,
            "extension": target.extension,
            "original_name": target.original_name,
            "updated_at": iso_dt(target.updated_at),
            "version_token": _version_token(target.updated_at),
        },
    }


def serialize_saved_filter(sf) -> dict:
    return {
        "id": sf.pk,
        "name": sf.name,
        "scope": sf.scope,
        "query_string": sf.query_string,
        "query_params": sf.query_params,
        "created_at": iso_dt(sf.created_at),
        "updated_at": iso_dt(sf.updated_at),
        "version_token": _version_token(sf.updated_at),
    }


def _visible_material_taxonomy(
    material,
    *,
    allowed_group_id_set,
    allowed_collection_id_set,
    folder_path_map=None,
    fields=None,
):
    if fields is None or "groups" in fields or "group_ids" in fields:
        groups = [
            serialize_group_summary(g)
            for g in visible_material_groups(None, material, allowed_group_ids=allowed_group_id_set)
        ]
    else:
        groups = []
    if fields is None or "collections" in fields or "collection_ids" in fields:
        collections = [
            serialize_collection_summary(c)
            for c in visible_material_collections(None, material, allowed_collection_ids=allowed_collection_id_set)
        ]
    else:
        collections = []

    need_folder_obj = fields is None or "folder" in fields
    need_folder_meta = need_folder_obj or "folder_id" in fields or "folder_accessible" in fields
    if (
        need_folder_meta
        and material.folder_id
        and material.folder
        and material.folder.deleted_at is None
        and (allowed_group_id_set is None or material.folder.group_id in allowed_group_id_set)
    ):
        folder_id = material.folder_id
        folder_accessible = True
        if need_folder_obj:
            resolved_path = (
                folder_path_map.get(material.folder_id) if folder_path_map is not None else None
            ) or folder_path(material.folder)
            folder_data = {
                "id": material.folder.pk,
                "name": material.folder.name,
                "group_id": material.folder.group_id,
                "path": resolved_path,
                "updated_at": iso_dt(material.folder.updated_at),
                "version_token": _version_token(material.folder.updated_at),
            }
        else:
            folder_data = None
    else:
        folder_id = None
        folder_data = None
        folder_accessible = material.folder_id is None if need_folder_meta else False

    return groups, collections, folder_id, folder_data, folder_accessible


def serialize_material_summary(
    material,
    *,
    allowed_group_id_set,
    allowed_collection_id_set,
    starred_ids=None,
    folder_path_map=None,
    snippet=None,
    snippet_source=None,
    fields=None,
    extra_fields=None,
) -> dict:
    groups, collections, folder_id, folder_data, folder_accessible = _visible_material_taxonomy(
        material,
        allowed_group_id_set=allowed_group_id_set,
        allowed_collection_id_set=allowed_collection_id_set,
        folder_path_map=folder_path_map,
        fields=fields,
    )
    current_version = (
        serialize_version(
            material.current_version,
            current_version_id=material.current_version_id,
            include_created_by=True,
        )
        if material.current_version_id
        else None
    )
    payload = {
        "id": material.pk,
        "title": material.title,
        "description": material.description,
        "record_type": material.record_type,
        "extra_metadata": dict(material.extra_metadata or {}),
        "tags": split_tags(material.tags),
        "tags_raw": material.tags,
        "document_date": material.document_date.isoformat() if material.document_date else None,
        "created_at": iso_dt(material.created_at),
        "updated_at": iso_dt(material.updated_at),
        "version_token": _version_token(material.updated_at),
        "category": serialize_category_summary(material.category),
        "category_id": material.category_id,
        "groups": groups,
        "group_ids": [g["id"] for g in groups],
        "collections": collections,
        "collection_ids": [c["id"] for c in collections],
        "folder_id": folder_id,
        "folder": folder_data,
        "folder_accessible": folder_accessible,
        "uploaded_by": serialize_user_summary(material.uploaded_by),
        "current_version": current_version,
        "original_name": material.original_name,
        "extension": material.extension,
        "processing_status": material.processing_status,
        "starred": bool(starred_ids and material.pk in starred_ids),
        "publication": serialize_publication(material),
        "snippet": snippet,
        "snippet_source": snippet_source,
    }
    if extra_fields:
        payload.update(extra_fields)
    if fields is not None:
        return {key: payload[key] for key in fields if key in payload}
    return payload


def serialize_material_detail(
    material,
    *,
    user,
    allowed_group_id_set,
    allowed_collection_id_set,
    versions,
    is_starred: bool,
    star_count: int,
    can_manage: bool,
    annotations,
    relation_pairs,
    folder_path_map=None,
    token=None,
) -> dict:
    groups, collections, folder_id, folder_data, folder_accessible = _visible_material_taxonomy(
        material,
        allowed_group_id_set=allowed_group_id_set,
        allowed_collection_id_set=allowed_collection_id_set,
        folder_path_map=folder_path_map,
    )
    current_version_id = material.current_version_id
    return {
        "id": material.pk,
        "title": material.title,
        "description": material.description,
        "record_type": material.record_type,
        "extra_metadata": dict(material.extra_metadata or {}),
        "tags": split_tags(material.tags),
        "tags_raw": material.tags,
        "document_date": material.document_date.isoformat() if material.document_date else None,
        "created_at": iso_dt(material.created_at),
        "updated_at": iso_dt(material.updated_at),
        "version_token": _version_token(material.updated_at),
        "starred": bool(is_starred),
        "star_count": star_count,
        "can_manage": bool(can_manage),
        "processing_status": material.processing_status,
        "category": serialize_category_summary(material.category),
        "category_id": material.category_id,
        "groups": groups,
        "group_ids": [g["id"] for g in groups],
        "collections": collections,
        "collection_ids": [c["id"] for c in collections],
        "folder_id": folder_id,
        "folder": folder_data,
        "folder_accessible": folder_accessible,
        "uploaded_by": serialize_user_summary(material.uploaded_by),
        "current_version_id": current_version_id,
        "current_version": serialize_version(
            material.current_version,
            current_version_id=current_version_id,
            include_created_by=True,
        ),
        "versions": [
            serialize_version(v, current_version_id=current_version_id, include_created_by=True) for v in versions
        ],
        "publication": serialize_publication(material),
        "citations": serialize_citations(material),
        "annotations": [serialize_annotation(ann, user=user, token=token) for ann in annotations],
        "relations": [
            serialize_relation(rel, target, material_id=material.pk, user=user, can_manage_source=can_manage)
            for rel, target in relation_pairs
        ],
    }


def serialize_material_detail_for_user(
    material,
    *,
    user,
    allowed_group_id_set=None,
    allowed_collection_id_set=None,
    token=None,
) -> dict:
    is_unrestricted = is_unrestricted_staff(user, token=token)
    if allowed_group_id_set is None and not is_unrestricted:
        allowed_group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
        allowed_group_id_set = set(allowed_group_ids)
        if allowed_collection_id_set is None:
            allowed_collection_id_set = set(
                accessible_collections(user, allowed_group_ids=allowed_group_ids, token=token).values_list(
                    "pk", flat=True
                )
            )
    elif allowed_collection_id_set is None and not is_unrestricted:
        allowed_collection_id_set = set(
            accessible_collections(user, allowed_group_ids=list(allowed_group_id_set), token=token).values_list(
                "pk", flat=True
            )
        )

    material = (
        Material.objects.select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups", "collections")
        .get(pk=material.pk)
    )
    versions = list(
        material.versions.select_related("created_by").defer("extracted_text").order_by("-version_number", "-pk")
    )
    is_starred = StarredMaterial.objects.filter(user=user, material=material).exists()
    star_count = StarredMaterial.objects.filter(material=material).count()
    annotations = list(
        material.annotations.select_related("author", "edited_by", "version")
        .defer("version__extracted_text")
        .order_by("created_at", "pk")
    )
    relation_pairs = MaterialRelation.relation_pairs_for(material, accessible_materials(user, token=token))
    return serialize_material_detail(
        material,
        user=user,
        allowed_group_id_set=allowed_group_id_set,
        allowed_collection_id_set=allowed_collection_id_set,
        versions=versions,
        is_starred=is_starred,
        star_count=star_count,
        can_manage=can_manage_material(user, material, token=token),
        annotations=annotations,
        relation_pairs=relation_pairs,
        token=token,
    )
