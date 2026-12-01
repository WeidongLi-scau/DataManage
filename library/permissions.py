from django.db.models import Exists, OuterRef, Q

from .models import ArchiveGroup, Material, MaterialCollection

_UNSET = object()


def accessible_groups(user):
    groups = ArchiveGroup.objects.filter(is_active=True)
    if user.is_superuser or user.is_staff:
        return groups
    return groups.filter(Q(members=user) | Q(managers=user) | Q(is_public=True)).distinct()


def accessible_materials(user, include_deleted=False, *, allowed_group_ids=None, include_extracted_text=False):
    queryset = Material.objects.select_related("current_version", "uploaded_by").prefetch_related("groups")
    if not include_extracted_text:
        queryset = queryset.defer("current_version__extracted_text")
    if not include_deleted:
        queryset = queryset.filter(deleted_at__isnull=True).filter(
            Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True)
        )
    if user.is_superuser or user.is_staff:
        return queryset
    group_membership = Material.groups.through.objects.filter(material_id=OuterRef("pk"))
    if allowed_group_ids is not None:
        if not allowed_group_ids:
            return queryset.none()
        return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=allowed_group_ids)))
    return queryset.filter(Exists(group_membership.filter(archivegroup_id__in=accessible_groups(user).values("pk"))))


def can_manage_material(user, material):
    return user.is_superuser or user.is_staff or material.uploaded_by_id == user.id


def manageable_groups(user):
    groups = ArchiveGroup.objects.filter(is_active=True)
    if user.is_superuser or user.is_staff:
        return groups
    return groups.filter(managers=user).distinct()


def accessible_collections(user, *, allowed_group_ids=None):
    qs = MaterialCollection.objects.filter(is_active=True)
    through = MaterialCollection.groups.through.objects.filter(materialcollection_id=OuterRef("pk"))
    if allowed_group_ids is not None:
        if not allowed_group_ids:
            return qs.none()
        return qs.filter(Exists(through.filter(archivegroup_id__in=allowed_group_ids)))
    return qs.filter(Exists(through.filter(archivegroup_id__in=accessible_groups(user).values("pk"))))


def can_manage_collection(user, collection):
    return user.is_superuser or user.is_staff or collection.groups.filter(managers=user).exists()


def visible_group_id_set(user):
    """Return allowed ArchiveGroup IDs for UI/export display, or None if unrestricted (staff/superuser)."""
    if user is None or not user.is_authenticated:
        return set()
    if user.is_superuser or user.is_staff:
        return None
    return set(accessible_groups(user).values_list("pk", flat=True))


def visible_collection_id_set(user, *, allowed_group_ids=_UNSET):
    """Return allowed MaterialCollection IDs for UI display, or None if unrestricted (staff/superuser)."""
    if user is None or not user.is_authenticated:
        return set()
    if user.is_superuser or user.is_staff:
        return None
    if allowed_group_ids is _UNSET:
        group_ids = list(accessible_groups(user).values_list("pk", flat=True))
    elif allowed_group_ids is None:
        return None
    else:
        group_ids = list(allowed_group_ids)
    return set(accessible_collections(user, allowed_group_ids=group_ids).values_list("pk", flat=True))


def managed_group_id_set(user):
    """Return manageable ArchiveGroup IDs for collection management UI, or None if unrestricted."""
    if user is None or not user.is_authenticated:
        return set()
    if user.is_superuser or user.is_staff:
        return None
    return set(manageable_groups(user).values_list("pk", flat=True))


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
