"""Manager-only review plans. All writes use the existing review metadata workflow."""

from collections import Counter
from dataclasses import dataclass
from datetime import date

from django.core import signing
from django.db import transaction

from library.models import ArchiveGroup, Folder, GroupMembership, Material
from library.permissions import (
    RESTRICTED_SECURITY_ROLES,
    accessible_materials,
    locked_folder_tree_id_set,
    manageable_groups,
)
from library.services.material_ops import update_material_review_metadata, version_token_for_datetime
from library.services.research import group_people, meeting_people
from library.services.review_queue import review_queues
from library.services.review_workload import suggest, workload
from library.services.validation import parse_ascii_int, parse_safe_date

PAGE_SIZE = 25
SALT = "library.review_dispatch.v1"


class PlanChanged(Exception):
    """The signed selection no longer matches the user's authorized queue."""


@dataclass
class Row:
    item: Material
    options: list
    suggested: int | None
    selected: int | None
    locked: bool
    deadline: date | None = None
    reviewer: object = None


def pending(user):
    qs = accessible_materials(user).select_related("folder__group")
    return review_queues(user, qs)[1]


def _groups(item):
    groups = {g.pk: g for g in item.groups.all() if g.is_active}
    if item.folder_id and item.folder.group.is_active:
        groups[item.folder.group_id] = item.folder.group
    return groups


def snapshot(items):
    # Membership changes need not bump the material timestamp.
    return [
        [
            m.pk,
            version_token_for_datetime(m.updated_at),
            sorted(_groups(m)),
            m.folder_id,
            m.uploaded_by_id,
            m.current_version_id,
            m.due_date.isoformat() if m.due_date else None,
        ]
        for m in items
    ]


def ticket(user, group, items, plan=None):
    return signing.dumps([user.pk, group.pk, snapshot(items), plan], salt=SALT, compress=True)


def read_ticket(user, group, token, action):
    try:
        actor, project, expected, plan = signing.loads(token, salt=SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise PlanChanged from exc
    if actor != user.pk or project != group.pk or (plan is None) != (action == "preview"):
        raise PlanChanged
    return expected, plan


def restore_items(user, group, expected, *, lock=False):
    ids = [s[0] for s in expected]
    if lock:
        # Follow the group → folder → material order of bulk organization.
        gids = {gid for s in expected for gid in s[2]}
        folders = {s[3] for s in expected if s[3]}
        for model, keys in ((ArchiveGroup, gids), (Folder, folders), (Material, ids)):
            list(model.objects.select_for_update().filter(pk__in=keys).order_by("pk").values_list("pk", flat=True))
        if not manageable_groups(user).filter(pk=group.pk).exists():
            raise PlanChanged
    items = {m.pk: m for m in pending(user).filter(groups=group, pk__in=ids)}
    if len(items) != len(ids):
        raise PlanChanged
    ordered = [items[pk] for pk in ids]
    if snapshot(ordered) != expected:
        raise PlanChanged
    return ordered


def roster(user, group, items, today):
    people = list(group_people(group).exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES))
    scope = {item.pk: _groups(item) for item in items}
    # A shared record may have additional private groups. Resolve their memberships in bulk.
    extra = {g.pk: g for groups in scope.values() for g in groups.values() if not g.is_public and g.pk != group.pk}
    members = {
        gid: {u.pk for u in group_people_list} for gid, group_people_list in meeting_people(extra.values()).items()
    }
    locked_folders = locked_folder_tree_id_set([item.folder for item in items])
    locked = {item.pk for item in items if item.is_locked or item.folder_id in locked_folders}
    managers = {}
    if locked:
        # Locked materials can only be approved by a full manager or unrestricted staff.
        gids = set().union(*(scope[pk] for pk in locked))
        for gid, uid in ArchiveGroup.managers.through.objects.filter(archivegroup_id__in=gids).values_list(
            "archivegroup_id", "user_id"
        ):
            managers.setdefault(gid, set()).add(uid)
        for gid, uid, role in GroupMembership.objects.filter(group_id__in=gids).values_list(
            "group_id", "user_id", "role"
        ):
            ids = managers.setdefault(gid, set())
            if role == GroupMembership.Role.MANAGER:
                ids.add(uid)
            else:
                ids.discard(uid)
    candidates = {}
    for item in items:
        required = extra.keys() & scope[item.pk].keys()
        candidates[item.pk] = [
            p
            for p in people
            if p.pk != item.uploaded_by_id
            and (
                p.is_superuser
                or p.is_staff
                or (
                    all(p.pk in members[gid] for gid in required)
                    and (item.pk not in locked or all(p.pk in managers.get(gid, ()) for gid in scope[item.pk]))
                )
            )
        ]
    loads = workload(user, group, people, today)
    picks = suggest(items, candidates, loads)
    rows = [Row(m, candidates[m.pk], picks[m.pk], picks[m.pk], m.pk in locked) for m in items]
    return people, loads, rows


def parse_selection(data, rows):
    picks = {}
    for row in rows:
        key = f"reviewer_{row.item.pk}"
        value = data.get(key)
        if not value:
            continue
        pk = parse_ascii_int(value, min_value=1)
        if pk is None or len(data.getlist(key)) != 1:
            raise PlanChanged
        picks[str(row.item.pk)] = pk
    return {"picks": picks, "deadline": data.get("deadline", ""), "replace": data.get("replace") == "yes"}


def project_rows(rows, plan, today):
    """Use the same date policy and per-item eligibility for preview, edit and commit."""
    raw = plan["deadline"]
    date = parse_safe_date(raw)
    for row in rows:
        row.selected = plan["picks"].get(str(row.item.pk))
        if row.selected is None:
            continue
        row.reviewer = next((p for p in row.options if p.pk == row.selected), None)
        if not row.reviewer:
            raise PlanChanged
        row.deadline = date if plan["replace"] else row.item.due_date or date
    if not plan["picks"]:
        return "请至少为一份资料选择审阅人。"
    if (raw and (date is None or date < today)) or (not raw and plan["replace"]):
        return "请选择今天或之后的截止日期。"
    return ""


def projections(people, loads, rows):
    counts = Counter(row.selected for row in rows if row.selected)
    return [
        dict(person=p, current=loads[p.pk], added=counts[p.pk], after=loads[p.pk].total + counts[p.pk]) for p in people
    ]


@transaction.atomic
def apply_plan(user, group, expected, plan, today, enqueue_index_fn):
    items = restore_items(user, group, expected, lock=True)
    _, _, rows = roster(user, group, items, today)
    if project_rows(rows, plan, today):
        raise PlanChanged
    selected = [row for row in rows if row.selected]
    for row in selected:
        update_material_review_metadata(
            user,
            row.item,
            assigned_reviewer=row.reviewer,
            due_date=row.deadline,
            expected_updated_at=version_token_for_datetime(row.item.updated_at),
            enqueue_index_fn=enqueue_index_fn,
        )
    return len(selected)
