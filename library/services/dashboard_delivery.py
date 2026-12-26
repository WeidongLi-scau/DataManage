"""Project delivery status follows the same version and evidence rules as the research desk."""

from django.db.models import Exists, OuterRef

from library.models import DeliveryCheck
from library.permissions import accessible_groups, accessible_materials
from library.services.folders import compute_deliverable_checklist
from library.services.research import checked_flags


def _materials(user, group):
    # A visible shared material does not grant access to its other projects.
    project = accessible_groups(user).filter(pk=group.pk)
    return accessible_materials(user).filter(groups__in=project).order_by("-updated_at", "-pk")


def _unchecked(materials):
    return materials.filter(~Exists(DeliveryCheck.objects.filter(material_id=OuterRef("pk"))))


def delivery_summary(user, group):
    """Missing includes never-checked items. Version changes are an independent signal."""
    materials = _materials(user, group)
    flags = checked_flags(user, materials.select_related(None), project=group)
    unchecked = _unchecked(materials).count()
    total = unchecked + len(flags)
    complete = sum(not item.missing for item in flags.values())
    # Folder templates expose names and paths even in a project with no visible materials.
    folders = None
    if accessible_groups(user).filter(pk=group.pk).exists():
        folders = compute_deliverable_checklist(user, group)
    return {
        "total": total,
        "complete": complete,
        "missing": total - complete,
        "changed": sum(item.changed for item in flags.values()),
        "gap": sum(bool(item.gap) for item in flags.values()),
        "recheck": sum(bool(item.recheck) for item in flags.values()),
        "unchecked": unchecked,
        "folders": folders,
    }


def delivery_queue(user, group, kind, *, query=""):
    """Return a pageable material queryset for one delivery status."""
    materials = _materials(user, group)
    if query:
        materials = materials.filter(title__icontains=query)
    if kind == "unchecked":
        return _unchecked(materials)
    if kind not in ("complete", "missing", "changed", "gap", "recheck"):
        return materials.none()
    flags = checked_flags(user, materials.select_related(None), project=group)
    if kind in ("changed", "gap", "recheck"):
        return materials.filter(pk__in=[pk for pk, item in flags.items() if getattr(item, kind)])
    complete = [pk for pk, item in flags.items() if not item.missing]
    if kind == "missing":
        return materials.exclude(pk__in=complete)
    return materials.filter(pk__in=complete)
