"""Research records are always projected through current material visibility."""

import hashlib
import json
from typing import NamedTuple

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import DateField, Exists, F, Func, OuterRef, Q, Value

from library.models import (
    ArchiveGroup,
    DeliveryCheck,
    DeliveryFollowUp,
    ExperimentRecord,
    GroupMembership,
    Material,
    MaterialRelation,
    MaterialVersion,
    ProjectTask,
    QualityDecision,
    ReadingMeeting,
)
from library.permissions import (
    _user_role_map_for_groups,
    accessible_groups,
    accessible_materials,
    is_unrestricted_staff,
    managed_group_id_set,
)


def visible_ids(user):
    return accessible_materials(user).order_by().values("pk")


def group_people(group):
    return (
        get_user_model()
        .objects.filter(
            Q(pk__in=group.members.all()) | Q(pk__in=group.managers.all()) | Q(group_memberships__group=group),
            is_active=True,
        )
        .distinct()
        .order_by("username")
    )


def related_materials(user, material):
    outgoing = MaterialRelation.objects.filter(from_material=material).values("to_material")
    incoming = MaterialRelation.objects.filter(to_material=material).values("from_material")
    return (
        accessible_materials(user)
        .filter(Q(pk__in=outgoing) | Q(pk__in=incoming), current_version__isnull=False)
        .order_by("title", "pk")
    )


def fingerprint(material):
    pub = getattr(material, "publication", None)
    values = [
        material.title,
        material.lifecycle_status,
        material.description,
        material.delivery_required,
        material.current_version_id,
        material.current_version.sha256 if material.current_version_id else "",
    ]
    if pub:
        values.extend([str(getattr(pub, field.attname)) for field in pub._meta.concrete_fields])
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def is_lead(user, material):
    ids = {g.pk for g in material.groups.all() if g.is_active}
    return is_unrestricted_staff(user) or bool(ids and ids.issubset(managed_group_id_set(user) or set()))


def delivery_rows(material, related, checks=None):
    by_id = {obj.pk: obj for obj in related}
    if checks is None:
        checks = (
            material.delivery_checks.all()
            .select_related("version", "evidence", "checked_by")
            .defer("version__extracted_text", "evidence__extracted_text")
        )
    latest = {}
    previous = {}
    history = []
    for check in checks:
        previous.setdefault(check.kind, check.pk)
        # Redact inaccessible checks only after determining which entry supersedes older evidence.
        if check.version.material_id != material.pk or (
            check.kind not in {"source", "final"}
            and not check.waived
            and not check.gap
            and (not check.evidence_id or check.evidence.material_id not in by_id)
        ):
            latest.setdefault(check.kind, None)
            continue
        latest.setdefault(check.kind, check)
        history.append(check)
    signature = fingerprint(material)
    rows = []
    for kind, label in DeliveryCheck.Kind.choices:
        check = latest.get(kind)
        evidence = by_id.get(check.evidence.material_id) if check and check.evidence_id else None
        current = check and check.version_id == material.current_version_id and check.fingerprint == signature
        required = kind in {"final", "source", *material.delivery_required}
        valid = bool(
            current
            and not check.gap
            and (not check.evidence_id or evidence and evidence.current_version_id == check.evidence_id)
        )
        rows.append(
            dict(
                kind=kind,
                label=label,
                check=check,
                previous=previous.get(kind, 0),
                evidence=evidence,
                valid=valid,
                required=required,
                gap=bool(current and check.gap and required),
                optional=kind not in {"final", "source"},
            )
        )
    return rows, history


def experiments_for(user):
    ids = visible_ids(user)
    return (
        ExperimentRecord.objects.filter(
            version__material_id__in=ids,
            code__material_id__in=ids,
            dataset__material_id__in=ids,
            output__material_id__in=ids,
        )
        .select_related(
            "author", "verified_by", *[f"{name}__material" for name in ("version", "code", "dataset", "output")]
        )
        .defer(*(f"{name}__extracted_text" for name in ("version", "code", "dataset", "output")))
    )


def meetings_for(user):
    return (
        ReadingMeeting.objects.filter(
            group__in=accessible_groups(user),
            version__material_id__in=visible_ids(user),
            version__material__groups=F("group"),
        )
        .select_related("group", "version__material", "presenter", "organizer")
        .defer("version__extracted_text")
    )


def writable_groups(user, material):
    groups = list(accessible_groups(user).filter(materials=material))
    roles = _user_role_map_for_groups(user, {g.pk for g in groups})
    return [g for g in groups if roles.get(g.pk) in {"manager", "editor", "contributor"}]


def meeting_people(groups):
    # Union the legacy M2M and current membership records in a fixed number of queries.
    ids = [g.pk for g in groups]
    members = {gid: set() for gid in ids}
    if not ids:
        return {}
    for table, field in [
        (ArchiveGroup.members.through, "archivegroup_id"),
        (ArchiveGroup.managers.through, "archivegroup_id"),
        (GroupMembership, "group_id"),
    ]:
        for gid, uid in table.objects.filter(**{field + "__in": ids}).values_list(field, "user_id"):
            members[gid].add(uid)
    people = (
        get_user_model()
        .objects.filter(is_active=True)
        .select_related("account_state")
        .in_bulk(set().union(*members.values()))
    )
    return {
        gid: sorted([people[uid] for uid in uids if uid in people], key=lambda u: u.username)
        for gid, uids in members.items()
    }


def version_options(user, material):
    return (
        MaterialVersion.objects.filter(
            material__in=related_materials(user, material).values("pk"), pk=F("material__current_version_id")
        )
        .select_related("material")
        .defer("extracted_text")
        .order_by("material__title", "pk")
    )


def handover_manifest(user, group, owner, *, lock=False):
    # A multi-project item must be handled separately by its managers.
    shared = Material.groups.through.objects.exclude(archivegroup=group).values("material_id")
    items = accessible_materials(user).filter(groups=group, uploaded_by=owner).exclude(pk__in=shared).order_by("pk")
    if lock:
        items = items.select_for_update(of=("self",))
    return list(items.values_list("pk", "current_version_id", "lifecycle_status", "assigned_reviewer_id"))


def quality_queues(user, *, reviewed=False):
    papers = accessible_materials(user).filter(record_type="publication")
    dated = papers.filter(publication__publication_date__isnull=False, publication__publication_year__isnull=False)
    if connection.vendor == "postgresql":
        # Keep the indexed date column bare. Zero is allowed by PositiveSmallIntegerField
        # but is not a valid MAKE_DATE year.
        from django.db.models.functions import Greatest

        year = Greatest(F("publication__publication_year"), Value(1))
        first = Func(year, Value(1), Value(1), function="MAKE_DATE", output_field=DateField())
        last = Func(year, Value(12), Value(31), function="MAKE_DATE", output_field=DateField())
        conflict = dated.filter(
            Q(publication__publication_year=0)
            | Q(publication__publication_date__lt=first)
            | Q(publication__publication_date__gt=last)
        )
    else:
        conflict = dated.exclude(publication__publication_date__year=F("publication__publication_year"))
    queues = {
        "attachment": ("缺少附件", papers.filter(current_version=None)),
        "year": ("缺少年份", papers.filter(publication__publication_year=None)),
        "doi": ("缺少 DOI", papers.filter(Q(publication=None) | Q(publication__doi=""))),
        "conflict": ("出版日期与年份不一致", conflict),
        "journal": ("未关联期刊 / 会议", papers.filter(publication__journal=None)),
    }

    result = {}
    for key, (label, qs) in queues.items():
        decision = Exists(
            QualityDecision.objects.filter(material_id=OuterRef("pk"), issue=key, snapshot=OuterRef("updated_at"))
        )
        result[key] = (label, qs.filter(decision if reviewed else ~decision))
    return result


def delivery_archive(user, material, rows, payload):
    import tempfile
    import zipfile

    from django.core.serializers.json import DjangoJSONEncoder

    from .exports import (
        MAX_COLLECTION_EXPORT_BYTES,
        _safe_archive_leaf,
        _write_archive_material_file,
        build_folder_bibtex,
    )

    if not rows or not all(row["valid"] for row in rows):
        raise ValueError("Incomplete delivery")
    expected = {material.pk: material.current_version_id}
    for row in rows:
        if obj := row["evidence"]:
            expected[obj.pk] = row["check"].evidence_id
    files = accessible_materials(user).filter(pk__in=expected).select_related("folder__group", "publication").in_bulk()
    if len(files) != len(expected) or any(files[pk].current_version_id != vid for pk, vid in expected.items()):
        raise ValueError("Changed delivery")
    if fingerprint(files[material.pk]) != fingerprint(material):
        raise ValueError("Changed metadata")
    if sum(obj.current_version.file_size for obj in files.values()) > MAX_COLLECTION_EXPORT_BYTES:
        raise ValueError("Too large")
    output = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with zipfile.ZipFile(output, "w") as archive:
            payload["files"] = []
            for pk, vid in expected.items():
                obj = files[pk]
                version = obj.current_version
                if version.material_id != pk or not version.original_file or version.status != "ready":
                    raise ValueError("Unavailable file")
                name = f"files/{pk}-{vid}-" + _safe_archive_leaf(version.original_name, "file")
                _write_archive_material_file(archive, name, obj, version, user=user)
                payload["files"].append(dict(path=name, material=pk, version=vid, source_sha256=version.sha256))
            archive.writestr("MANIFEST.json", json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2))
            if bib := build_folder_bibtex(files.values()):
                archive.writestr("references.bib", bib)
        output.seek(0)
        return output
    except Exception:
        output.close()
        raise


def delivery_flags(rows, required, version_id):
    missing = next((r["label"] for r in rows if not r["valid"] and (not r["optional"] or r["kind"] in required)), "")
    changed = any(
        r["check"]
        and not r["valid"]
        and (
            r["check"].version_id != version_id
            or r["evidence"]
            and r["evidence"].current_version_id != r["check"].evidence_id
        )
        for r in rows
    )
    return missing, changed


class DeliveryFlags(NamedTuple):
    missing: str
    changed: bool
    gap: str
    recheck: str


def checked_flags(user, qs, *, project=None):
    """Inspect only previously checked records, in bounded batches, never load attachment text."""
    from collections import defaultdict

    from django.db.models import Max

    ids = qs.filter(Exists(DeliveryCheck.objects.filter(material_id=OuterRef("pk"))))
    done = DeliveryFollowUp.objects.filter(
        gap_id=OuterRef("pk"),
        task__status=ProjectTask.Status.DONE,
        task__group__in=accessible_groups(user, include_public=False),
        task__group__materials=OuterRef("material_id"),
    )
    if project:
        done = done.filter(task__group=project)
    flags = {}
    for batch in _batches(
        ids.order_by("pk")
        .select_related("publication", "current_version")
        .prefetch_related(None)
        .iterator(chunk_size=300)
    ):
        keys = [obj.pk for obj in batch]
        latest = (
            DeliveryCheck.objects.filter(material_id__in=keys)
            .order_by()
            .values("material_id", "kind")
            .annotate(last=Max("pk"))
            .values("last")
        )
        checks = defaultdict(list)
        for check in (
            DeliveryCheck.objects.filter(pk__in=latest)
            .annotate(recheck=Exists(done))
            .select_related("version", "evidence")
            .defer("version__extracted_text", "evidence__extracted_text")
        ):
            checks[check.material_id].append(check)
        edges = MaterialRelation.objects.filter(Q(from_material_id__in=keys) | Q(to_material_id__in=keys)).values_list(
            "from_material_id", "to_material_id"
        )
        related = defaultdict(set)
        for left, right in edges:
            related[left].add(right)
            related[right].add(left)
        targets = {c.evidence.material_id for values in checks.values() for c in values if c.evidence_id}
        visible = (
            accessible_materials(user)
            .prefetch_related(None)
            .select_related(None)
            .defer(None)
            .only("pk", "current_version_id")
            .filter(current_version__isnull=False)
            .in_bulk(targets)
        )
        for obj in batch:
            rows, _ = delivery_rows(obj, [visible[k] for k in related[obj.pk] if k in visible], checks[obj.pk])
            gaps = [row for row in rows if row["gap"]]
            flags[obj.pk] = DeliveryFlags(
                *delivery_flags(rows, obj.delivery_required, obj.current_version_id),
                gaps[0]["kind"] if gaps else "",
                next((row["kind"] for row in gaps if row["check"].recheck), ""),
            )
    return flags


def _batches(objects):
    from itertools import islice

    while batch := list(islice(objects, 300)):
        yield batch


def tasks_for(user, *, mine=False):
    from library.models import MeetingTask

    tasks = MeetingTask.objects.filter(meeting__in=meetings_for(user).order_by().values("pk")).select_related(
        "meeting", "assignee", "meeting__group"
    )
    if mine:
        tasks = tasks.filter(assignee=user).filter(
            Exists(
                ArchiveGroup.members.through.objects.filter(
                    archivegroup_id=OuterRef("meeting__group_id"), user_id=user.pk
                )
            )
            | Exists(
                ArchiveGroup.managers.through.objects.filter(
                    archivegroup_id=OuterRef("meeting__group_id"), user_id=user.pk
                )
            )
            | Exists(GroupMembership.objects.filter(group_id=OuterRef("meeting__group_id"), user=user))
        )
    return tasks
