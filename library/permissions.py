from django.db.models import Exists, OuterRef, Q

from .models import ArchiveGroup, Material, MaterialCollection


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
