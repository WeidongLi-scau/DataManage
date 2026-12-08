from django.db.models import Exists, OuterRef, Q

from .models import ArchiveGroup, Folder, Material, MaterialCollection, MaterialVersion

_UNSET = object()


def _is_active_user(user) -> bool:
    return bool(user is not None and getattr(user, "is_authenticated", False) and getattr(user, "is_active", False))


def token_allowed_group_id_set(user, token=None) -> set[int] | None:
    """Return allowed ArchiveGroup IDs when token is group-scoped, or None when unscoped."""
    if token is None or not token.is_group_scoped:
        return None
    if not _is_active_user(user):
        return set()
    return set(accessible_groups(user, token=token).values_list("pk", flat=True))


def accessible_groups(user, *, token=None):
    if not _is_active_user(user):
        return ArchiveGroup.objects.none()
    groups = ArchiveGroup.objects.filter(is_active=True)
    if not (user.is_superuser or user.is_staff):
        groups = groups.filter(Q(members=user) | Q(managers=user) | Q(is_public=True)).distinct()
    if token is not None and token.is_group_scoped:
        scoped_ids = token.configured_allowed_group_ids()
        if not scoped_ids:
            return ArchiveGroup.objects.none()
        groups = groups.filter(pk__in=scoped_ids)
    return groups


def accessible_materials(
    user,
    include_deleted=False,
    *,
    allowed_group_ids=None,
    include_extracted_text=False,
    token=None,
):
    queryset = Material.objects.select_related("current_version", "uploaded_by").prefetch_related("groups")
    if not include_extracted_text:
        queryset = queryset.defer("current_version__extracted_text")
    if not include_deleted:
        queryset = queryset.filter(deleted_at__isnull=True).filter(
            Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True)
        )
    if not _is_active_user(user):
        return queryset.none()
    group_membership = Material.groups.through.objects.filter(material_id=OuterRef("pk"))
    if token is not None and token.is_group_scoped:
        effective_ids = token_allowed_group_id_set(user, token)
        if allowed_group_ids is not None:
            effective_ids &= set(allowed_group_ids)
        if not effective_ids:
            return queryset.none()
        return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=effective_ids)))
    if allowed_group_ids is not None:
        if not allowed_group_ids:
            return queryset.none()
        return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=allowed_group_ids)))
    if user.is_superuser or user.is_staff:
        return queryset
    return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=accessible_groups(user).values("pk"))))


def can_publish_to_group(user, group, *, token=None) -> bool:
    if not _is_active_user(user) or group is None or not group.is_active:
        return False
    if token is not None and token.is_group_scoped:
        if group.pk not in token.configured_allowed_group_ids():
            return False
    return bool(
        user.is_staff
        or user.is_superuser
        or group.is_public
        or group.members.filter(pk=user.pk).exists()
        or group.managers.filter(pk=user.pk).exists()
    )


def can_manage_material(user, material, *, managed_group_ids=_UNSET, token=None):
    if not _is_active_user(user):
        return False
    active_group_ids = None
    if token is not None and token.is_group_scoped:
        token_allowed_ids = token_allowed_group_id_set(user, token)
        active_group_ids = {group.pk for group in material.groups.all() if group.is_active}
        if not active_group_ids or not active_group_ids.issubset(token_allowed_ids):
            return False
    if user.is_superuser or user.is_staff:
        return True
    if material.uploaded_by_id == user.pk:
        return True
    if managed_group_ids is _UNSET:
        managed_group_ids = managed_group_id_set(user, token=token)
    if not managed_group_ids:
        return False
    if active_group_ids is None:
        active_group_ids = {group.pk for group in material.groups.all() if group.is_active}
    return bool(active_group_ids) and active_group_ids.issubset(managed_group_ids)


def manageable_groups(user, *, token=None):
    if not _is_active_user(user):
        return ArchiveGroup.objects.none()
    groups = ArchiveGroup.objects.filter(is_active=True)
    if not (user.is_superuser or user.is_staff):
        groups = groups.filter(managers=user).distinct()
    if token is not None and token.is_group_scoped:
        scoped_ids = token.configured_allowed_group_ids()
        if not scoped_ids:
            return ArchiveGroup.objects.none()
        groups = groups.filter(pk__in=scoped_ids)
    return groups


def can_access_recycle_bin(user) -> bool:
    return _is_active_user(user)


def can_purge_recycle_bin(user) -> bool:
    return bool(_is_active_user(user) and (user.is_staff or user.is_superuser))


def accessible_recycle_bin_materials(user, *, managed_group_ids=_UNSET, token=None):
    base_qs = accessible_materials(user, include_deleted=True, token=token).filter(deleted_at__isnull=False)
    if not _is_active_user(user):
        return base_qs.none()
    if (user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped):
        return base_qs
    if token is not None and token.is_group_scoped:
        token_allowed_ids = token_allowed_group_id_set(user, token)
        if not token_allowed_ids:
            return base_qs.none()
        base_qs = base_qs.exclude(
            Exists(
                Material.groups.through.objects.filter(
                    material_id=OuterRef("pk"),
                    archivegroup__is_active=True,
                ).exclude(archivegroup_id__in=token_allowed_ids)
            )
        )
    if managed_group_ids is _UNSET:
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = managed_group_ids
    if managed_ids is None:
        return base_qs
    own_q = Q(uploaded_by=user)
    if not managed_ids:
        return base_qs.filter(own_q)
    managed_q = (
        Exists(
            Material.groups.through.objects.filter(
                material_id=OuterRef("pk"),
                archivegroup_id__in=managed_ids,
            )
        )
        & (Q(folder__isnull=True) | Q(folder__group_id__in=managed_ids))
        & ~Exists(
            Material.groups.through.objects.filter(
                material_id=OuterRef("pk"),
                archivegroup__is_active=True,
            ).exclude(archivegroup_id__in=managed_ids)
        )
    )
    return base_qs.filter(own_q | managed_q)


def accessible_recycle_bin_folders(user, *, managed_group_ids=_UNSET, token=None):
    if not _is_active_user(user):
        return Folder.objects.none()
    if (user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped):
        return Folder.objects.filter(deleted_at__isnull=False)
    if managed_group_ids is _UNSET:
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = managed_group_ids
    if managed_ids is None:
        return Folder.objects.filter(deleted_at__isnull=False)
    if not managed_ids:
        return Folder.objects.none()
    return Folder.objects.filter(deleted_at__isnull=False, group_id__in=managed_ids)


def can_restore_deleted_material(user, material, *, managed_group_ids=_UNSET, token=None) -> bool:
    if not _is_active_user(user) or material is None or material.deleted_at is None:
        return False
    if managed_group_ids is _UNSET:
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = managed_group_ids
    if not can_manage_material(user, material, managed_group_ids=managed_ids, token=token):
        return False
    if not (user.is_staff or user.is_superuser) or (token is not None and token.is_group_scoped):
        allowed_ids = set(accessible_groups(user, token=token).values_list("pk", flat=True))
        active_group_ids = {group.pk for group in material.groups.all() if group.is_active}
        if not (active_group_ids & allowed_ids):
            return False
    if managed_ids is not None and material.uploaded_by_id != user.pk:
        if material.folder_id and material.folder and material.folder.group_id not in managed_ids:
            return False
    return True


def accessible_collections(user, *, allowed_group_ids=None, token=None):
    qs = MaterialCollection.objects.filter(is_active=True)
    through = MaterialCollection.groups.through.objects.filter(materialcollection_id=OuterRef("pk"))
    if token is not None and token.is_group_scoped:
        effective_ids = token_allowed_group_id_set(user, token)
        if allowed_group_ids is not None:
            effective_ids &= set(allowed_group_ids)
        if not effective_ids:
            return qs.none()
        return qs.filter(Exists(through.filter(archivegroup_id__in=effective_ids)))
    if allowed_group_ids is not None:
        if not allowed_group_ids:
            return qs.none()
        return qs.filter(Exists(through.filter(archivegroup_id__in=allowed_group_ids)))
    if not _is_active_user(user):
        return qs.none()
    return qs.filter(Exists(through.filter(archivegroup_id__in=accessible_groups(user).values("pk"))))


def can_manage_collection(user, collection):
    if not _is_active_user(user):
        return False
    return user.is_superuser or user.is_staff or collection.groups.filter(is_active=True, managers=user).exists()


def visible_group_id_set(user, *, token=None):
    """Return allowed ArchiveGroup IDs for UI/export display, or None if unrestricted (staff/superuser)."""
    if not _is_active_user(user):
        return set()
    if (user.is_superuser or user.is_staff) and not (token is not None and token.is_group_scoped):
        return None
    return set(accessible_groups(user, token=token).values_list("pk", flat=True))


def visible_collection_id_set(user, *, allowed_group_ids=_UNSET, token=None):
    """Return allowed MaterialCollection IDs for UI display, or None if unrestricted (staff/superuser)."""
    if not _is_active_user(user):
        return set()
    if (user.is_superuser or user.is_staff) and not (token is not None and token.is_group_scoped):
        return None
    if allowed_group_ids is _UNSET:
        group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
    elif allowed_group_ids is None:
        return None
    else:
        group_ids = list(allowed_group_ids)
    return set(accessible_collections(user, allowed_group_ids=group_ids, token=token).values_list("pk", flat=True))


def managed_group_id_set(user, *, token=None):
    """Return manageable ArchiveGroup IDs for collection management UI, or None if unrestricted."""
    if not _is_active_user(user):
        return set()
    if (user.is_superuser or user.is_staff) and not (token is not None and token.is_group_scoped):
        return None
    return set(manageable_groups(user, token=token).values_list("pk", flat=True))


def requires_public_upload_confirmation(allowed_groups, selected_groups) -> bool:
    """Require explicit confirmation when uploading/importing to a public group while also having private groups."""
    if not any(getattr(group, "is_public", False) for group in selected_groups):
        return False
    if hasattr(allowed_groups, "filter"):
        return allowed_groups.filter(is_public=False).exists()
    return any(not getattr(group, "is_public", False) for group in allowed_groups)


def requires_public_exposure_confirmation(existing_groups, selected_groups) -> bool:
    """Require explicit confirmation when transitioning an existing material from private-only to public."""
    was_public = any(getattr(group, "is_public", False) for group in existing_groups)
    will_be_public = any(getattr(group, "is_public", False) for group in selected_groups)
    return (not was_public) and will_be_public


def visible_material_groups(user, material, *, allowed_group_ids=_UNSET):
    if allowed_group_ids is _UNSET:
        allowed_group_ids = visible_group_id_set(user)
    groups = sorted(material.groups.all(), key=lambda item: (item.name.casefold(), item.pk))
    return [
        group for group in groups if group.is_active and (allowed_group_ids is None or group.pk in allowed_group_ids)
    ]


def visible_material_collections(user, material, *, allowed_collection_ids=_UNSET):
    if allowed_collection_ids is _UNSET:
        allowed_collection_ids = visible_collection_id_set(user)
    collections = sorted(material.collections.all(), key=lambda item: (item.name.casefold(), item.pk))
    return [
        collection
        for collection in collections
        if collection.is_active and (allowed_collection_ids is None or collection.pk in allowed_collection_ids)
    ]


def visible_collection_groups(user, collection, *, allowed_group_ids=_UNSET):
    if allowed_group_ids is _UNSET:
        allowed_group_ids = managed_group_id_set(user)
    groups = sorted(collection.groups.all(), key=lambda item: (item.name.casefold(), item.pk))
    if allowed_group_ids is None:
        return groups
    return [group for group in groups if group.pk in allowed_group_ids]


def find_accessible_hash_matches(
    user,
    hashes,
    *,
    token=None,
    include_can_manage: bool = False,
) -> dict[str, list[dict]]:
    unique_hashes: list[str] = []
    seen_hashes: set[str] = set()
    for raw_hash in hashes or ():
        if not isinstance(raw_hash, str):
            continue
        cleaned = raw_hash.strip().lower()
        if len(cleaned) != 64 or not all(ch in "0123456789abcdef" for ch in cleaned):
            continue
        if cleaned not in seen_hashes:
            seen_hashes.add(cleaned)
            unique_hashes.append(cleaned)
    matches_by_hash: dict[str, list[dict]] = {h: [] for h in unique_hashes}
    if not _is_active_user(user) or not unique_hashes:
        return matches_by_hash

    accessible_qs = accessible_materials(user, token=token)
    versions_qs = (
        MaterialVersion.objects.filter(material__in=accessible_qs, sha256__in=unique_hashes)
        .select_related("material")
        .defer("extracted_text")
        .order_by("material_id", "-version_number", "-pk")
    )
    if include_can_manage:
        versions_qs = versions_qs.prefetch_related("material__groups")
        managed_ids = managed_group_id_set(user, token=token)
    else:
        managed_ids = _UNSET

    seen_per_hash: dict[str, set[int]] = {h: set() for h in unique_hashes}
    for ver in versions_qs:
        if ver.material_id in seen_per_hash[ver.sha256]:
            continue
        seen_per_hash[ver.sha256].add(ver.material_id)
        entry = {
            "material_id": ver.material_id,
            "title": ver.material.title,
            "version_id": ver.pk,
            "version_number": ver.version_number,
            "is_current": ver.pk == ver.material.current_version_id,
        }
        if include_can_manage:
            entry["can_manage"] = can_manage_material(
                user,
                ver.material,
                managed_group_ids=managed_ids,
                token=token,
            )
        matches_by_hash[ver.sha256].append(entry)
    return matches_by_hash
