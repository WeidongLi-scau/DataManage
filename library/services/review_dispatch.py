"""Manager-only review plans. All writes use the existing review metadata workflow."""

from collections import Counter
from dataclasses import dataclass
from datetime import date

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction

from library.models import ArchiveGroup, Folder, GroupMembership, Material
from library.permissions import (
    RESTRICTED_SECURITY_ROLES,
    accessible_materials,
    locked_folder_tree_id_set,
    manageable_groups,
    managed_group_id_set,
)
from library.services.material_ops import version_token_for_datetime
from library.services.material_ops._common import _schedule_material_reindex
from library.services.material_ops.lifecycle import _save_review_metadata
from library.services.notifications import _store_notification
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
    folder_locked: bool
    deadline: date | None = None
    reviewer: object = None
    unavailable: str = ""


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


def _lock_batch(expected):
    # Follow the group → folder → material order of bulk organization.
    groups = {gid for s in expected for gid in s[2]}
    folders = {s[3] for s in expected if s[3]}
    ids = [s[0] for s in expected]
    for model, keys in ((ArchiveGroup, groups), (Folder, folders), (Material, ids)):
        list(model.objects.select_for_update().filter(pk__in=keys).order_by("pk").values_list("pk", flat=True))


def restore_items(user, group, expected):
    ids = [s[0] for s in expected]
    items = {m.pk: m for m in pending(user).filter(groups=group, pk__in=ids)}
    if len(items) != len(ids):
        raise PlanChanged
    ordered = [items[pk] for pk in ids]
    if snapshot(ordered) != expected:
        raise PlanChanged
    return ordered


def _eligible_rows(group, items):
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
    rows = []
    for item in items:
        required = extra.keys() & scope[item.pk].keys()
        options = [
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
        row = Row(
            item,
            options,
            None,
            None,
            locked=item.pk in locked,
            folder_locked=item.folder_id in locked_folders,
            deadline=item.due_date,
        )
        if not options:
            if not people:
                row.unavailable = "请先核对项目成员的账号状态与角色。"
            elif all(p.pk == item.uploaded_by_id for p in people):
                row.unavailable = "上传者不能审阅自己的资料，请添加其他成员。"
            elif row.locked:
                row.unavailable = "锁定资料需要有管理权限的审阅人。"
            else:
                row.unavailable = "请核对成员是否有权访问全部关联项目。"
        rows.append(row)
    return people, rows


def roster(user, group, items, today):
    people, rows = _eligible_rows(group, items)
    loads = workload(user, group, people, today)
    picks = suggest(items, {r.item.pk: r.options for r in rows}, loads)
    for row in rows:
        row.selected = row.suggested = picks[row.item.pk]
    return people, loads, rows


def parse_selection(data, rows):
    picks = {}
    if len(data.getlist("deadline")) > 1 or len(data.getlist("replace")) > 1:
        raise PlanChanged
    for row in rows:
        key = f"reviewer_{row.item.pk}"
        value = data.get(key)
        if len(data.getlist(key)) > 1:
            raise PlanChanged
        if not value:
            continue
        pk = parse_ascii_int(value, min_value=1)
        if pk is None:
            raise PlanChanged
        picks[str(row.item.pk)] = pk
    return {"picks": picks, "deadline": data.get("deadline", ""), "replace": data.get("replace") == "yes"}


def project_rows(rows, plan, today):
    """Use the same date policy and per-item eligibility for preview, edit and commit."""
    raw = plan["deadline"]
    deadline = parse_safe_date(raw)
    for row in rows:
        row.selected = plan["picks"].get(str(row.item.pk))
        if row.selected is None:
            continue
        row.reviewer = next((p for p in row.options if p.pk == row.selected), None)
        if not row.reviewer:
            raise PlanChanged
        row.deadline = deadline if plan["replace"] else row.item.due_date or deadline
    if not plan["picks"]:
        return "请至少为一份资料选择审阅人。"
    if (raw and (deadline is None or deadline < today)) or (not raw and plan["replace"]):
        return "请选择今天或之后的截止日期。"
    return ""


def batch_summary(rows, today):
    dates = [r.deadline for r in rows if r.selected]
    undated = dates.count(None)
    return dict(
        selected=len(dates),
        dated=len(dates) - undated,
        undated=undated,
        overdue=sum(d is not None and d < today for d in dates),
        skipped=len(rows) - len(dates),
    )


def projections(people, loads, rows):
    counts = Counter(row.selected for row in rows if row.selected)
    return [
        dict(person=p, current=loads[p.pk], added=counts[p.pk], after=loads[p.pk].total + counts[p.pk]) for p in people
    ]


def _notify_assigned(*, recipient, actor, material, group, **fields):
    # The locked roster already checked active status, membership of this
    # project and access to every other private project for each recipient.
    if recipient.pk == actor.pk:
        return
    if not group or not group.is_active:
        group = next(g for g in material.groups.all() if g.is_active)
    _store_notification(recipient=recipient, actor=actor, material=material, group=group, **fields)


@transaction.atomic
def apply_plan(user, group, expected, plan, today, enqueue_index_fn):
    # Only reuse records read after acquiring the locks. pending() rechecks
    # visibility and management of every active material group in one query.
    _lock_batch(expected)
    user = get_user_model().objects.select_related("account_state").filter(pk=user.pk, is_active=True).first()
    if user is None or not manageable_groups(user).filter(pk=group.pk).exists():
        raise PlanChanged
    items = restore_items(user, group, expected)
    _, rows = _eligible_rows(group, items)
    if project_rows(rows, plan, today):
        raise PlanChanged
    selected = [row for row in rows if row.selected]
    if len(selected) != len(plan["picks"]):
        raise PlanChanged
    managed = managed_group_id_set(user)
    # A locked folder can belong to a group outside the material's M2M.
    # Match can_manage_material's additional folder check without reloading ancestors.
    if managed is not None and any(r.folder_locked and r.item.folder.group_id not in managed for r in selected):
        raise PlanChanged
    for row in selected:
        _save_review_metadata(
            user,
            row.item,
            assigned_reviewer=row.reviewer,
            parsed_due_date=row.deadline,
            notify=_notify_assigned,
        )
    _schedule_material_reindex(
        [row.item.pk for row in selected],
        [row.item.current_version_id for row in selected if row.item.current_version_id],
        enqueue_index_fn=enqueue_index_fn,
    )
    return len(selected)
