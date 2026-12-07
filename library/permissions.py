from django.db.models import Exists, OuterRef, Q

from .models import ArchiveGroup, Material, MaterialCollection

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
    if not _is_active_user(user):
        return False
    if user.is_superuser or user.is_staff:
        return True
    return manageable_groups(user).exists()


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
