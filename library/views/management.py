import secrets

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.db.models.functions import Concat
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from ..forms import (
    ArchiveGroupForm,
    FolderTemplateForm,
    GroupMembershipAddForm,
    GroupOwnershipTransferForm,
    JournalForm,
    ManagedUserCreateForm,
    ManagedUserEditForm,
    MaterialCategoryForm,
    MaterialCollectionForm,
    TagRenameMergeForm,
)
from ..models import (
    ArchiveGroup,
    AuditLog,
    FolderTemplate,
    GroupMembership,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    PersonalAccessToken,
    Tag,
    UserAccountState,
)
from ..permissions import (
    can_manage_collection,
    can_manage_group_membership,
    can_transfer_group_ownership,
    manageable_groups,
    managed_group_id_set,
    sync_group_membership_from_m2ms,
)
from ..services.audit import (
    AUDIT_ACTION_GROUP_LABELS,
    AUDIT_ACTION_GROUPS,
    AUDIT_ACTION_LABELS,
    AUDIT_EXPORT_MAX_ROWS,
    audit_csv_response,
    build_audit_diff,
    describe_audit_action,
    filter_audit_logs,
    format_audit_details,
    scrub_sensitive_audit_value,
)
from ..services.material_ops import (
    BulkOrganizeError,
    batch_transfer_material_ownership,
    manage_group_membership,
    rename_or_merge_tag,
)
from ..services.material_query import accessible_tag_counts
from ..services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul
from ._helpers import _audit, _call_audit, _call_enqueue_index_materials, collection_manager_view, staff_view
from .search import bump_facet_catalog_version


def _clean_query(request):
    return strip_nul(request.GET.get("q") or "").strip()[:120]


def _user_audit_snapshot(target_user) -> dict:
    groups = list(target_user.archive_groups.order_by("pk").values_list("pk", "name"))
    return {
        "username": target_user.username,
        "first_name": target_user.first_name,
        "last_name": target_user.last_name,
        "email": target_user.email,
        "is_active": bool(target_user.is_active),
        "is_staff": bool(target_user.is_staff),
        "archive_group_ids": [pk for pk, _ in groups],
        "archive_group_names": [name for _, name in groups],
    }


def _group_meta_snapshot(group_obj) -> dict:
    return {
        "name": group_obj.name,
        "description": group_obj.description,
        "is_public": bool(group_obj.is_public),
        "is_active": bool(group_obj.is_active),
    }


def _group_role_snapshot(relation_manager) -> tuple[list[int], list[str]]:
    rows = list(relation_manager.order_by("pk").values_list("pk", "username"))
    return [pk for pk, _ in rows], [username for _, username in rows]


def _collection_audit_snapshot(col_obj) -> dict:
    groups = list(col_obj.groups.order_by("pk").values_list("pk", "name"))
    return {
        "name": col_obj.name,
        "description": col_obj.description,
        "is_active": bool(col_obj.is_active),
        "group_ids": [pk for pk, _ in groups],
        "group_names": [name for _, name in groups],
    }


def _category_audit_snapshot(cat_obj) -> dict:
    return {
        "name": cat_obj.name,
        "sort_order": cat_obj.sort_order,
        "description": cat_obj.description,
        "is_active": bool(cat_obj.is_active),
    }


def _journal_audit_snapshot(journal_obj) -> dict:
    return {
        "name": journal_obj.name,
        "abbreviation": journal_obj.abbreviation,
        "is_active": bool(journal_obj.is_active),
    }


@staff_view
@never_cache
def management_home(request):
    context = {
        "user_count": get_user_model().objects.filter(is_active=True).count(),
        "group_count": ArchiveGroup.objects.filter(is_active=True).count(),
        "collection_count": MaterialCollection.objects.filter(is_active=True).count(),
        "category_count": MaterialCategory.objects.filter(is_active=True).count(),
        "journal_count": Journal.objects.filter(is_active=True).count(),
    }
    return render(request, "library/manage_home.html", context)


@staff_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_users(request, user_id=None):
    user_model = get_user_model()
    user = get_object_or_404(user_model, pk=user_id) if user_id else None
    if user and not request.user.is_superuser and (user.is_superuser or (user.is_staff and user.pk != request.user.pk)):
        raise Http404
    all_active_groups = list(ArchiveGroup.objects.filter(is_active=True).order_by("name", "pk"))
    public_groups = [g for g in all_active_groups if g.is_public]
    private_groups = [g for g in all_active_groups if not g.is_public]
    groups = ArchiveGroup.objects.filter(is_active=True, is_public=False).order_by("name")
    credentials = None
    if request.method == "POST":
        before_user_map = _user_audit_snapshot(user) if user is not None else {}
        old_member_group_ids = (
            set(user.archive_groups.filter(is_active=True, is_public=False).values_list("pk", flat=True))
            if user is not None
            else set()
        )
        managed_group_objs = (
            list(user.managed_archive_groups.filter(is_active=True).order_by("name", "pk")) if user is not None else []
        )
        form = (
            ManagedUserEditForm(
                request.POST, instance=user, group_queryset=groups, group_choices=private_groups, actor=request.user
            )
            if user
            else ManagedUserCreateForm(request.POST, group_queryset=groups, group_choices=private_groups)
        )
        if form.is_valid():
            retained_managed_names = []
            was_active = before_user_map.get("is_active", True) if user_id else True
            with transaction.atomic():
                if user_id:
                    user = form.save()
                    after_user_map = _user_audit_snapshot(user)
                    audit_details = {"username": user.username, **build_audit_diff(before_user_map, after_user_map)}
                    new_member_group_ids = {g.pk for g in form.cleaned_data["archive_groups"]}
                    removed_member_ids = old_member_group_ids - new_member_group_ids
                    retained_managed_names = [g.name for g in managed_group_objs if g.pk in removed_member_ids]
                    if was_active and not user.is_active:
                        token_ids, prefixes = PersonalAccessToken.revoke_all_active_for_user(user, now=timezone.now())
                        if token_ids:
                            AuditLog.objects.create(
                                actor=request.user,
                                action="token.force_revoke",
                                object_type="User",
                                object_id=str(user.pk),
                                details={
                                    "target_user_id": user.pk,
                                    "target_username": user.username,
                                    "token_prefixes": prefixes,
                                    "revoked_token_ids": token_ids,
                                    "revoked_count": len(token_ids),
                                    "reason": "account_deactivated",
                                },
                            )
                else:
                    user = form.save(commit=False)
                    initial_password = secrets.token_urlsafe(18)
                    user.set_password(initial_password)
                    user.save()
                    user.archive_groups.set(form.cleaned_data["archive_groups"])
                    UserAccountState.objects.create(user=user)
                    credentials = {"username": user.username, "password": initial_password}
                    audit_details = scrub_sensitive_audit_value({"before": {}, "after": _user_audit_snapshot(user)})
                AuditLog.objects.create(
                    actor=request.user,
                    action="account.update" if user_id else "account.create",
                    object_type="User",
                    object_id=str(user.pk),
                    details=audit_details,
                )
            if user_id:
                messages.success(request, f"成员账户“{user.username}”已保存。")
                if retained_managed_names:
                    names_text = "、".join(retained_managed_names)
                    messages.warning(
                        request,
                        f"已取消“{user.username}”在 {names_text} 的成员身份，但该用户仍为上述分组的负责人，仍保有对应分组访问与管理权；如需彻底移除请前往“项目与课题组”调整负责人。",
                    )
                return redirect("manage_users")
            user = None
            form = ManagedUserCreateForm(group_queryset=groups, group_choices=private_groups)
    else:
        form = (
            ManagedUserEditForm(instance=user, group_queryset=groups, group_choices=private_groups, actor=request.user)
            if user
            else ManagedUserCreateForm(group_queryset=groups, group_choices=private_groups)
        )
    query = _clean_query(request)
    role_filter = strip_nul(request.GET.get("role") or "").strip().lower()
    if role_filter not in {"", "staff", "manager", "member"}:
        role_filter = ""
    status_filter = strip_nul(request.GET.get("status") or "").strip().lower()
    if status_filter not in {"", "active", "inactive", "has_pat"}:
        status_filter = ""
    now = timezone.now()
    active_pat_qs = (
        PersonalAccessToken.objects.filter(revoked_at__isnull=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .prefetch_related(Prefetch("allowed_groups", queryset=ArchiveGroup.objects.order_by("name", "pk")))
        .order_by("-created_at", "-pk")
    )
    active_group_qs = ArchiveGroup.objects.filter(is_active=True).order_by("name", "pk")
    users_qs = user_model.objects.prefetch_related(
        Prefetch("archive_groups", queryset=active_group_qs, to_attr="active_member_groups"),
        Prefetch("managed_archive_groups", queryset=active_group_qs, to_attr="active_managed_groups"),
        Prefetch("personal_access_tokens", queryset=active_pat_qs, to_attr="active_pat_list"),
    ).order_by("username", "pk")
    if not request.user.is_superuser:
        users_qs = users_qs.filter(is_superuser=False)
    if role_filter == "staff":
        users_qs = users_qs.filter(Q(is_staff=True) | Q(is_superuser=True))
    elif role_filter == "manager":
        users_qs = users_qs.filter(
            Exists(
                ArchiveGroup.managers.through.objects.filter(
                    user_id=OuterRef("pk"),
                    archivegroup__is_active=True,
                )
            )
        )
    elif role_filter == "member":
        users_qs = users_qs.filter(is_staff=False, is_superuser=False)
    if status_filter == "active":
        users_qs = users_qs.filter(is_active=True)
    elif status_filter == "inactive":
        users_qs = users_qs.filter(is_active=False)
    elif status_filter == "has_pat":
        users_qs = users_qs.filter(
            Exists(
                PersonalAccessToken.objects.filter(user_id=OuterRef("pk"), revoked_at__isnull=True).filter(
                    Q(expires_at__isnull=True) | Q(expires_at__gt=now)
                )
            )
        )
    if query:
        member_group_match = ArchiveGroup.members.through.objects.filter(
            user_id=OuterRef("pk"),
            archivegroup__is_active=True,
            archivegroup__name__icontains=query,
        )
        manager_group_match = ArchiveGroup.managers.through.objects.filter(
            user_id=OuterRef("pk"),
            archivegroup__is_active=True,
            archivegroup__name__icontains=query,
        )
        users_qs = users_qs.annotate(full_name_zh=Concat("last_name", "first_name")).filter(
            Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(email__icontains=query)
            | Q(full_name_zh__icontains=query)
            | Exists(member_group_match)
            | Exists(manager_group_match)
        )
    page_obj = Paginator(users_qs, 50).get_page(request.GET.get("page"))
    all_active_group_ids = {g.pk for g in all_active_groups}
    listed_by_pk = {}
    for listed_user in page_obj.object_list:
        listed_by_pk[listed_user.pk] = listed_user
        managed_map = {g.pk: g for g in listed_user.active_managed_groups}
        member_map = {g.pk: g for g in listed_user.active_member_groups}
        if not listed_user.is_active:
            listed_user.effective_access_status = "inactive"
            listed_user.effective_group_entries = []
            user_accessible_ids = set()
        elif listed_user.is_superuser or listed_user.is_staff:
            listed_user.effective_access_status = "staff"
            listed_user.effective_group_entries = [
                {"name": g.name, "is_manager": True, "is_public": g.is_public}
                for g in sorted(managed_map.values(), key=lambda g: (not g.is_public, g.name.casefold(), g.pk))
            ]
            user_accessible_ids = all_active_group_ids
        else:
            listed_user.effective_access_status = "regular"
            combined = {g.pk: g for g in public_groups}
            combined.update(member_map)
            combined.update(managed_map)
            listed_user.effective_group_entries = [
                {
                    "name": g.name,
                    "is_manager": g.pk in managed_map,
                    "is_public": g.is_public,
                }
                for g in sorted(combined.values(), key=lambda g: (not g.is_public, g.name.casefold(), g.pk))
            ]
            user_accessible_ids = set(combined.keys())
        for tok in listed_user.active_pat_list:
            tok.effective_allowed_groups = [
                g for g in tok.allowed_groups.all() if g.is_active and g.pk in user_accessible_ids
            ]
    filter_params = {}
    if query:
        filter_params["q"] = query
    if role_filter:
        filter_params["role"] = role_filter
    if status_filter:
        filter_params["status"] = status_filter
    filter_query = urlencode(filter_params)
    if user is None:
        editing_active_pats = []
    elif user.pk in listed_by_pk:
        editing_active_pats = listed_by_pk[user.pk].active_pat_list
    else:
        editing_active_pats = list(active_pat_qs.filter(user=user))
        if editing_active_pats:
            editing_accessible_ids = (
                set()
                if not user.is_active
                else (
                    all_active_group_ids
                    if (user.is_staff or user.is_superuser)
                    else (
                        {g.pk for g in public_groups}
                        | set(user.archive_groups.filter(is_active=True).values_list("pk", flat=True))
                        | set(user.managed_archive_groups.filter(is_active=True).values_list("pk", flat=True))
                    )
                )
            )
            for tok in editing_active_pats:
                tok.effective_allowed_groups = [
                    g for g in tok.allowed_groups.all() if g.is_active and g.pk in editing_accessible_ids
                ]
    editing_managed_groups = getattr(form, "managed_groups", []) if user is not None else []
    return render(
        request,
        "library/manage_users.html",
        {
            "form": form,
            "users": page_obj,
            "page_obj": page_obj,
            "query": query,
            "role_filter": role_filter,
            "status_filter": status_filter,
            "has_user_filters": bool(filter_params),
            "filter_query": filter_query,
            "editing": user,
            "editing_active_pats": editing_active_pats,
            "editing_managed_groups": editing_managed_groups,
            "public_groups": public_groups,
            "credentials": credentials,
        },
    )


@staff_view
@never_cache
@require_POST
def revoke_member_tokens(request, user_id):
    member = get_object_or_404(get_user_model(), pk=user_id)
    if not request.user.is_superuser and (member.is_superuser or (member.is_staff and member.pk != request.user.pk)):
        raise Http404
    now = timezone.now()
    raw_token_id = (request.POST.get("token_id") or "").strip()
    if raw_token_id:
        token_id = parse_ascii_int(raw_token_id, min_value=1, max_value=MAX_DB_INT32)
        if token_id is None:
            raise Http404
        with transaction.atomic():
            token = get_object_or_404(PersonalAccessToken.objects.select_for_update(), pk=token_id, user=member)
            if token.revoke(now=now):
                AuditLog.objects.create(
                    actor=request.user,
                    action="token.force_revoke",
                    object_type="PersonalAccessToken",
                    object_id=str(token.pk),
                    details={
                        "target_user_id": member.pk,
                        "target_username": member.username,
                        "token_prefixes": [token.prefix],
                        "revoked_count": 1,
                        "reason": "admin_force_revoke",
                    },
                )
                messages.success(request, f"已强制吊销 {member.username} 的令牌 {token.prefix}。")
            else:
                messages.info(request, f"令牌 {token.prefix} 此前已吊销。")
    else:
        with transaction.atomic():
            token_ids, prefixes = PersonalAccessToken.revoke_all_active_for_user(member, now=now)
            revoked_count = len(token_ids)
            if revoked_count:
                AuditLog.objects.create(
                    actor=request.user,
                    action="token.force_revoke",
                    object_type="User",
                    object_id=str(member.pk),
                    details={
                        "target_user_id": member.pk,
                        "target_username": member.username,
                        "token_prefixes": prefixes,
                        "revoked_count": revoked_count,
                        "reason": "admin_force_revoke",
                    },
                )
                messages.success(request, f"已强制吊销 {member.username} 的 {revoked_count} 个有效访问令牌。")
            else:
                messages.info(request, f"成员 {member.username} 当前没有有效访问令牌。")
    next_url = (request.POST.get("next") or "").strip()
    if (
        next_url
        and next_url.startswith("/manage/users/")
        and url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure())
    ):
        return redirect(next_url)
    return redirect("manage_users")


@staff_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_groups(request, group_id=None):
    group = get_object_or_404(ArchiveGroup, pk=group_id) if group_id else None
    if request.method == "POST" and request.POST.get("action") == "toggle_public_write":
        target_pk = (
            group.pk if group else parse_ascii_int(request.POST.get("group_id"), min_value=1, max_value=MAX_DB_INT32)
        )
        target_group = get_object_or_404(ArchiveGroup, pk=target_pk)
        with transaction.atomic():
            locked_group = ArchiveGroup.objects.select_for_update().get(pk=target_group.pk)
            before_val = bool(locked_group.allow_public_write)
            locked_group.allow_public_write = not before_val
            locked_group.save(update_fields=["allow_public_write"])
            AuditLog.objects.create(
                actor=request.user,
                action="group.public_write.update",
                object_type="ArchiveGroup",
                object_id=str(locked_group.pk),
                details={
                    "group_name": locked_group.name,
                    **build_audit_diff(
                        {"allow_public_write": before_val}, {"allow_public_write": locked_group.allow_public_write}
                    ),
                },
            )
        state_text = "允许所有活跃成员写入" if locked_group.allow_public_write else "仅管理员/员工可写入"
        messages.success(request, f"分组「{locked_group.name}」写入策略已更新为：{state_text}。")
        return redirect("manage_groups")
    before_meta = _group_meta_snapshot(group) if (request.method == "POST" and group) else {}
    before_member_ids, before_member_names = (
        _group_role_snapshot(group.members) if (request.method == "POST" and group) else ([], [])
    )
    before_manager_ids, before_manager_names = (
        _group_role_snapshot(group.managers) if (request.method == "POST" and group) else ([], [])
    )
    form = ArchiveGroupForm(request.POST or None, instance=group)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save(commit=False)
            if group and group.is_public:
                item.is_public = True
                item.is_active = True
            item.save()
            if not (group and group.is_public):
                form.save_m2m()
                sync_group_membership_from_m2ms(item)
            after_meta = _group_meta_snapshot(item)
            after_member_ids, after_member_names = _group_role_snapshot(item.members)
            after_manager_ids, after_manager_names = _group_role_snapshot(item.managers)
            if group:
                AuditLog.objects.create(
                    actor=request.user,
                    action="group.update",
                    object_type="ArchiveGroup",
                    object_id=str(item.pk),
                    details=scrub_sensitive_audit_value(
                        {"name": item.name, **build_audit_diff(before_meta, after_meta)}
                    ),
                )
            else:
                AuditLog.objects.create(
                    actor=request.user,
                    action="group.create",
                    object_type="ArchiveGroup",
                    object_id=str(item.pk),
                    details=scrub_sensitive_audit_value(
                        {
                            "before": {},
                            "after": {
                                **after_meta,
                                "member_ids": after_member_ids,
                                "manager_ids": after_manager_ids,
                            },
                        }
                    ),
                )
            if not (group and group.is_public):
                if before_member_ids != after_member_ids:
                    before_set = set(before_member_names)
                    after_set = set(after_member_names)
                    AuditLog.objects.create(
                        actor=request.user,
                        action="group.members.update",
                        object_type="ArchiveGroup",
                        object_id=str(item.pk),
                        details={
                            "group_name": item.name,
                            "before": {"ids": before_member_ids, "usernames": before_member_names},
                            "after": {"ids": after_member_ids, "usernames": after_member_names},
                            "added": sorted(after_set - before_set),
                            "removed": sorted(before_set - after_set),
                        },
                    )
                if before_manager_ids != after_manager_ids:
                    before_set = set(before_manager_names)
                    after_set = set(after_manager_names)
                    AuditLog.objects.create(
                        actor=request.user,
                        action="group.managers.update",
                        object_type="ArchiveGroup",
                        object_id=str(item.pk),
                        details={
                            "group_name": item.name,
                            "before": {"ids": before_manager_ids, "usernames": before_manager_names},
                            "after": {"ids": after_manager_ids, "usernames": after_manager_names},
                            "added": sorted(after_set - before_set),
                            "removed": sorted(before_set - after_set),
                        },
                    )
        messages.success(request, "项目/课题分组已保存。")
        return redirect("manage_groups")
    query = _clean_query(request)
    groups_qs = (
        ArchiveGroup.objects.annotate(
            member_count=Count("members", distinct=True),
            material_count=Count(
                "materials",
                filter=Q(materials__deleted_at__isnull=True)
                & (Q(materials__folder__isnull=True) | Q(materials__folder__deleted_at__isnull=True)),
                distinct=True,
            ),
        )
        .prefetch_related("managers")
        .order_by("-is_public", "name", "pk")
    )
    if query:
        manager_match = ArchiveGroup.managers.through.objects.annotate(
            mgr_full_name_zh=Concat("user__last_name", "user__first_name")
        ).filter(
            Q(archivegroup_id=OuterRef("pk"))
            & (
                Q(user__username__icontains=query)
                | Q(user__first_name__icontains=query)
                | Q(user__last_name__icontains=query)
                | Q(mgr_full_name_zh__icontains=query)
            )
        )
        groups_qs = groups_qs.filter(Q(name__icontains=query) | Q(description__icontains=query) | Exists(manager_match))
    page_obj = Paginator(groups_qs, 50).get_page(request.GET.get("page"))
    filter_query = urlencode({"q": query}) if query else ""
    return render(
        request,
        "library/manage_groups.html",
        {
            "form": form,
            "groups": page_obj,
            "page_obj": page_obj,
            "query": query,
            "filter_query": filter_query,
            "editing": group,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def group_membership_manage(request, group_id):
    group = get_object_or_404(ArchiveGroup, pk=group_id)
    if not can_manage_group_membership(request.user, group):
        raise Http404

    user_model = get_user_model()
    can_transfer = can_transfer_group_ownership(request.user, group)
    existing_user_ids = list(GroupMembership.objects.filter(group=group).values_list("user_id", flat=True))
    add_candidates = (
        user_model.objects.filter(is_active=True, is_superuser=False)
        .exclude(pk__in=existing_user_ids)
        .order_by("username", "pk")
    )
    from_candidates = (
        user_model.objects.filter(
            Q(pk__in=existing_user_ids)
            | Q(uploaded_materials__deleted_at__isnull=True, uploaded_materials__groups=group)
        )
        .distinct()
        .order_by("username", "pk")
    )
    to_candidates = (
        user_model.objects.filter(
            Q(is_active=True)
            & (
                Q(
                    group_memberships__group=group,
                    group_memberships__role__in=[
                        GroupMembership.Role.CONTRIBUTOR,
                        GroupMembership.Role.EDITOR,
                        GroupMembership.Role.MANAGER,
                    ],
                )
                | Q(is_staff=True)
                | Q(is_superuser=True)
            )
        )
        .distinct()
        .order_by("username", "pk")
    )

    add_form = GroupMembershipAddForm(
        request.POST if (request.method == "POST" and request.POST.get("action") == "add_member") else None,
        user_queryset=add_candidates,
    )
    transfer_form = GroupOwnershipTransferForm(
        request.POST if (request.method == "POST" and request.POST.get("action") == "transfer_ownership") else None,
        from_queryset=from_candidates,
        to_queryset=to_candidates,
    )

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "toggle_public_write":
            with transaction.atomic():
                locked_group = ArchiveGroup.objects.select_for_update().get(pk=group.pk)
                before_val = bool(locked_group.allow_public_write)
                locked_group.allow_public_write = not before_val
                locked_group.save(update_fields=["allow_public_write"])
                AuditLog.objects.create(
                    actor=request.user,
                    action="group.public_write.update",
                    object_type="ArchiveGroup",
                    object_id=str(locked_group.pk),
                    details={
                        "group_name": locked_group.name,
                        **build_audit_diff(
                            {"allow_public_write": before_val},
                            {"allow_public_write": locked_group.allow_public_write},
                        ),
                    },
                )
            state_text = "允许所有活跃成员写入" if locked_group.allow_public_write else "仅管理员/员工可写入"
            messages.success(request, f"分组「{locked_group.name}」写入策略已更新为：{state_text}。")
            return redirect("group_membership_manage", group_id=group.pk)
        if action == "add_member":
            if add_form.is_valid():
                try:
                    manage_group_membership(
                        request.user,
                        group,
                        add_form.cleaned_data["user"],
                        add_form.cleaned_data["role"],
                    )
                    messages.success(request, f"已更新成员 {add_form.cleaned_data['user'].username} 的分组角色。")
                    return redirect("group_membership_manage", group_id=group.pk)
                except BulkOrganizeError as exc:
                    messages.error(request, str(exc))
        elif action in {"set_role", "remove_member"}:
            target_uid = parse_ascii_int(request.POST.get("user_id"), min_value=1, max_value=MAX_DB_INT32)
            target_user = user_model.objects.filter(pk=target_uid).first() if target_uid else None
            if target_user is None:
                messages.error(request, "未找到指定的成员账号。")
            else:
                role_val = None if action == "remove_member" else (request.POST.get("role") or "").strip()
                try:
                    result = manage_group_membership(request.user, group, target_user, role_val)
                    if result.get("after_role") is None:
                        messages.success(request, f"已将 {target_user.username} 移出分组。")
                    else:
                        messages.success(
                            request,
                            f"已将 {target_user.username} 的角色更新为 {result['after_role']}。",
                        )
                    return redirect("group_membership_manage", group_id=group.pk)
                except BulkOrganizeError as exc:
                    messages.error(request, str(exc))
        elif action == "transfer_ownership":
            if not can_transfer:
                messages.error(request, "当前账户无权执行组内所有权批量移交。")
            elif transfer_form.is_valid():
                try:
                    result = batch_transfer_material_ownership(
                        request.user,
                        group,
                        transfer_form.cleaned_data["from_user"],
                        transfer_form.cleaned_data["to_user"],
                        enqueue_index_fn=_call_enqueue_index_materials,
                    )
                    messages.success(
                        request,
                        f"已将 {transfer_form.cleaned_data['from_user'].username} 在本组的 {result['transferred_count']} 份资料所有权移交给 {transfer_form.cleaned_data['to_user'].username}。",
                    )
                    return redirect("group_membership_manage", group_id=group.pk)
                except BulkOrganizeError as exc:
                    messages.error(request, str(exc))

    memberships = list(
        GroupMembership.objects.filter(group=group).select_related("user").order_by("role", "user__username")
    )
    upload_counts = {
        row["uploaded_by_id"]: row["total"]
        for row in Material.objects.filter(
            deleted_at__isnull=True,
            groups=group,
            uploaded_by_id__isnull=False,
        )
        .values("uploaded_by_id")
        .annotate(total=Count("pk"))
    }
    for membership in memberships:
        membership.material_count = upload_counts.get(membership.user_id, 0)

    return render(
        request,
        "library/group_members.html",
        {
            "group": group,
            "memberships": memberships,
            "role_choices": GroupMembership.Role.choices,
            "add_form": add_form,
            "transfer_form": transfer_form,
            "can_transfer": can_transfer,
            "total_group_materials": sum(upload_counts.values()),
        },
    )


@collection_manager_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_collections(request, collection_id=None):
    is_admin = request.user.is_superuser or request.user.is_staff
    groups = manageable_groups(request.user)
    collection = None
    if collection_id:
        collection = get_object_or_404(MaterialCollection, pk=collection_id)
        if not can_manage_collection(request.user, collection):
            raise Http404
    if collection:
        if is_admin:
            form_groups = (
                ArchiveGroup.objects.filter(Q(is_active=True) | Q(collections=collection)).distinct().order_by("name")
            )
        else:
            managed_ids = managed_group_id_set(request.user) or set()
            form_groups = (
                ArchiveGroup.objects.filter(
                    Q(is_active=True, pk__in=managed_ids)
                    | Q(pk__in=collection.groups.filter(pk__in=managed_ids).values("pk"))
                )
                .distinct()
                .order_by("name")
            )
    else:
        form_groups = groups
    initial_data = None
    if collection:
        initial_data = {
            "name": collection.name,
            "description": collection.description,
            "is_personal": not collection.groups.exists(),
            "groups": collection.groups.filter(pk__in=form_groups.values("pk")),
        }
    form = MaterialCollectionForm(
        request.POST if request.method == "POST" else None,
        group_queryset=form_groups,
        initial=initial_data,
    )
    if request.method == "POST" and form.is_valid():
        is_personal = bool(form.cleaned_data.get("is_personal"))
        selected_groups = list(form.cleaned_data["groups"])
        unmanaged_groups = (
            [] if (is_admin or not collection) else list(collection.groups.exclude(pk__in=form_groups.values("pk")))
        )
        final_groups = [] if (is_personal and not unmanaged_groups) else (selected_groups + unmanaged_groups)
        if is_personal and unmanaged_groups:
            form.add_error("is_personal", "该合集仍包含其他负责人管理的项目组，无法转为个人私密阅读清单。")
        elif not is_personal and not final_groups:
            form.add_error(
                "groups",
                "集合至少需要关联一个项目/课题组；如需创建仅自己可见的个人阅读清单，请勾选“个人私密阅读清单”。",
            )
        else:
            with transaction.atomic():
                if collection:
                    item = MaterialCollection.objects.select_for_update().get(pk=collection.pk)
                    before_col = _collection_audit_snapshot(item)
                    if not is_admin:
                        unmanaged_groups = list(item.groups.exclude(pk__in=form_groups.values("pk")))
                        if is_personal and unmanaged_groups:
                            form.add_error(
                                "is_personal", "该合集仍包含其他负责人管理的项目组，无法转为个人私密阅读清单。"
                            )
                            final_groups = None
                        else:
                            final_groups = [] if is_personal else (selected_groups + unmanaged_groups)
                else:
                    item = MaterialCollection(created_by=request.user)
                    before_col = {}
                if final_groups is not None:
                    item.name = form.cleaned_data["name"]
                    item.description = form.cleaned_data["description"]
                    item.save()
                    item.groups.set(final_groups)
                    after_col = _collection_audit_snapshot(item)
                    col_details = (
                        {"name": item.name, **build_audit_diff(before_col, after_col)}
                        if collection
                        else {"before": {}, "after": after_col}
                    )
                    AuditLog.objects.create(
                        actor=request.user,
                        action="collection.update" if collection else "collection.create",
                        object_type="MaterialCollection",
                        object_id=str(item.pk),
                        details=scrub_sensitive_audit_value(col_details),
                    )
            if not form.errors:
                messages.success(request, "资料集合 / 阅读清单已保存。")
                return redirect("manage_collections")
    query = _clean_query(request)
    collections_qs = (
        MaterialCollection.objects.filter(
            Q(groups__isnull=False) | Q(groups__isnull=True, created_by=request.user)
        ).distinct()
        if is_admin
        else MaterialCollection.objects.filter(
            Q(groups__in=groups) | Q(groups__isnull=True, created_by=request.user)
        ).distinct()
    )
    if query:
        col_group_match = MaterialCollection.groups.through.objects.filter(
            materialcollection_id=OuterRef("pk"),
            archivegroup__name__icontains=query,
        )
        if not is_admin:
            col_group_match = col_group_match.filter(archivegroup_id__in=groups.values("pk"))
        collections_qs = collections_qs.filter(
            Q(name__icontains=query) | Q(description__icontains=query) | Exists(col_group_match)
        )
    collections_qs = collections_qs.prefetch_related("groups").order_by("name", "pk")
    page_obj = Paginator(collections_qs, 50).get_page(request.GET.get("page"))
    filter_query = urlencode({"q": query}) if query else ""
    return render(
        request,
        "library/manage_collections.html",
        {
            "form": form,
            "collections": page_obj,
            "page_obj": page_obj,
            "query": query,
            "filter_query": filter_query,
            "editing": collection,
        },
    )


@staff_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_categories(request, category_id=None):
    category = get_object_or_404(MaterialCategory, pk=category_id) if category_id else None
    before_cat = _category_audit_snapshot(category) if (request.method == "POST" and category) else {}
    form = MaterialCategoryForm(request.POST or None, instance=category)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save()
            after_cat = _category_audit_snapshot(item)
            cat_details = (
                {"name": item.name, **build_audit_diff(before_cat, after_cat)}
                if category
                else {"before": {}, "after": after_cat}
            )
            AuditLog.objects.create(
                actor=request.user,
                action="category.update" if category else "category.create",
                object_type="MaterialCategory",
                object_id=str(item.pk),
                details=scrub_sensitive_audit_value(cat_details),
            )
            if category and before_cat.get("name") != after_cat.get("name"):
                material_ids = list(
                    Material.objects.filter(deleted_at__isnull=True, category=item).values_list("pk", flat=True)
                )
                if material_ids:
                    transaction.on_commit(lambda ids=list(material_ids): _call_enqueue_index_materials(ids))
        messages.success(request, "资料分类已保存。")
        return redirect("manage_categories")
    query = _clean_query(request)
    categories_qs = MaterialCategory.objects.order_by("sort_order", "name", "pk")
    if query:
        categories_qs = categories_qs.filter(Q(name__icontains=query) | Q(description__icontains=query))
    page_obj = Paginator(categories_qs, 50).get_page(request.GET.get("page"))
    filter_query = urlencode({"q": query}) if query else ""
    return render(
        request,
        "library/manage_categories.html",
        {
            "form": form,
            "categories": page_obj,
            "page_obj": page_obj,
            "query": query,
            "filter_query": filter_query,
            "editing": category,
        },
    )


@staff_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_journals(request, journal_id=None):
    journal = get_object_or_404(Journal, pk=journal_id) if journal_id else None
    before_journal = _journal_audit_snapshot(journal) if (request.method == "POST" and journal) else {}
    form = JournalForm(request.POST or None, instance=journal)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save()
            after_journal = _journal_audit_snapshot(item)
            journal_details = (
                {"name": item.name, **build_audit_diff(before_journal, after_journal)}
                if journal
                else {"before": {}, "after": after_journal}
            )
            AuditLog.objects.create(
                actor=request.user,
                action="journal.update" if journal else "journal.create",
                object_type="Journal",
                object_id=str(item.pk),
                details=scrub_sensitive_audit_value(journal_details),
            )
            if journal and (
                before_journal.get("name") != after_journal.get("name")
                or before_journal.get("abbreviation") != after_journal.get("abbreviation")
                or before_journal.get("is_active") != after_journal.get("is_active")
            ):
                material_ids = list(
                    Material.objects.filter(
                        deleted_at__isnull=True,
                        record_type=Material.RecordType.PUBLICATION,
                        publication__journal=item,
                    ).values_list("pk", flat=True)
                )
                if material_ids:
                    transaction.on_commit(lambda ids=list(material_ids): _call_enqueue_index_materials(ids))
        messages.success(request, "期刊目录已保存。")
        return redirect("manage_journals")
    query = _clean_query(request)
    journals_qs = Journal.objects.order_by("name", "pk")
    if query:
        journals_qs = journals_qs.filter(Q(name__icontains=query) | Q(abbreviation__icontains=query))
    page_obj = Paginator(journals_qs, 50).get_page(request.GET.get("page"))
    filter_query = urlencode({"q": query}) if query else ""
    return render(
        request,
        "library/manage_journals.html",
        {
            "form": form,
            "journals": page_obj,
            "page_obj": page_obj,
            "query": query,
            "filter_query": filter_query,
            "editing": journal,
        },
    )


@staff_view
@never_cache
@require_http_methods(["GET"])
def manage_audit(request):
    queryset = filter_audit_logs(request.GET)
    active_filters = {
        "actor": strip_nul(request.GET.get("actor", "")).strip(),
        "action": strip_nul(request.GET.get("action", "")).strip(),
        "date_from": strip_nul(request.GET.get("date_from", "")).strip(),
        "date_to": strip_nul(request.GET.get("date_to", "")).strip(),
        "q": strip_nul(request.GET.get("q", "")).strip(),
    }

    if request.GET.get("export") == "csv":
        max_pk = AuditLog.objects.order_by("-pk").values_list("pk", flat=True).first()
        export_qs = queryset.filter(pk__lte=max_pk) if max_pk is not None else queryset.none()
        export_count = export_qs[:AUDIT_EXPORT_MAX_ROWS].count()
        _call_audit(
            _audit,
            request,
            "audit.export",
            None,
            count=export_count,
            filters={k: v for k, v in active_filters.items() if v},
        )
        return audit_csv_response(export_qs)

    paginator = Paginator(queryset, 50)
    page_obj = paginator.get_page(request.GET.get("page"))
    for entry in page_obj.object_list:
        group_label, action_label = describe_audit_action(entry.action)
        entry.group_label = group_label
        entry.action_label = action_label
        entry.details_summary = format_audit_details(entry.details)

    filter_pairs = [(k, v) for k, v in active_filters.items() if v]
    filter_query = urlencode(filter_pairs)
    csv_export_query = urlencode([*filter_pairs, ("export", "csv")])

    actor_choices = get_user_model().objects.order_by("username").only("id", "username", "first_name", "last_name")
    db_actions = set(AuditLog.objects.order_by().values_list("action", flat=True).distinct())
    action_groups = [
        (key, AUDIT_ACTION_GROUP_LABELS[key], [(act, AUDIT_ACTION_LABELS.get(act, act)) for act in actions])
        for key, actions in AUDIT_ACTION_GROUPS.items()
    ]
    extra_actions = sorted(db_actions - set(AUDIT_ACTION_LABELS))

    return render(
        request,
        "library/manage_audit.html",
        {
            "page_obj": page_obj,
            "total_count": paginator.count,
            "filters": active_filters,
            "has_filters": bool(filter_pairs),
            "filter_query": filter_query,
            "csv_export_query": csv_export_query,
            "actor_choices": actor_choices,
            "action_groups": action_groups,
            "extra_actions": extra_actions,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage_tags(request):
    is_admin = bool(request.user.is_staff or request.user.is_superuser)
    managed = manageable_groups(request.user)
    if not (is_admin or managed.exists()):
        raise Http404

    if request.method == "POST":
        form = TagRenameMergeForm(request.POST)
        if form.is_valid():
            source_tag = Tag.objects.filter(pk=form.cleaned_data["source_tag_id"]).first()
            if source_tag is None:
                messages.error(request, "未找到源标签。")
            else:
                try:
                    result = rename_or_merge_tag(
                        request.user,
                        source_tag,
                        form.cleaned_data["target_name"],
                        enqueue_index_fn=_call_enqueue_index_materials,
                    )
                    if result["updated_count"]:
                        bump_facet_catalog_version()
                    messages.success(
                        request,
                        f"已将标签「{result['source_tag']}」重命名/合并为「{result['target_tag']}」，共更新 {result['updated_count']} 份资料。",
                    )
                    return redirect("manage_tags")
                except BulkOrganizeError as exc:
                    messages.error(request, str(exc))
        else:
            for errs in form.errors.values():
                for err in errs:
                    messages.error(request, err)

    query = _clean_query(request)
    tags = accessible_tag_counts(request.user, query=query, limit=120)
    return render(
        request,
        "library/manage_tags.html",
        {
            "tags": tags,
            "query": query,
            "is_admin": is_admin,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage_folder_templates(request, template_id=None):
    is_admin = bool(request.user.is_staff or request.user.is_superuser)
    managed = manageable_groups(request.user)
    if not (is_admin or managed.exists()):
        raise Http404

    managed_ids = set(managed.values_list("pk", flat=True))
    tpl = get_object_or_404(FolderTemplate, pk=template_id) if template_id else None
    if tpl is not None and not is_admin and tpl.group_id not in managed_ids:
        raise Http404

    group_qs = (
        ArchiveGroup.objects.filter(is_active=True).order_by("name")
        if is_admin
        else ArchiveGroup.objects.filter(pk__in=managed_ids, is_active=True).order_by("name")
    )

    if request.method == "POST" and request.POST.get("action") == "delete":
        target_id = parse_ascii_int(request.POST.get("template_id"), min_value=1, max_value=MAX_DB_INT32)
        target_tpl = get_object_or_404(FolderTemplate, pk=target_id)
        if not is_admin and target_tpl.group_id not in managed_ids:
            raise Http404
        with transaction.atomic():
            AuditLog.objects.create(
                actor=request.user,
                action="folder_template.delete",
                object_type="FolderTemplate",
                object_id=str(target_tpl.pk),
                details={"name": target_tpl.name, "group_id": target_tpl.group_id},
            )
            target_tpl.delete()
        messages.success(request, f"目录模板「{target_tpl.name}」已删除。")
        return redirect("manage_folder_templates")

    form = FolderTemplateForm(
        request.POST if request.method == "POST" else None,
        instance=tpl,
        group_queryset=group_qs,
        allow_global=is_admin,
    )
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save(commit=False)
            if not tpl:
                item.created_by = request.user
            item.save()
            AuditLog.objects.create(
                actor=request.user,
                action="folder_template.update" if tpl else "folder_template.create",
                object_type="FolderTemplate",
                object_id=str(item.pk),
                details={
                    "name": item.name,
                    "group_id": item.group_id,
                    "is_active": bool(item.is_active),
                },
            )
        messages.success(request, f"目录模板「{item.name}」已保存。")
        return redirect("manage_folder_templates")

    templates_qs = (
        FolderTemplate.objects.select_related("group", "created_by")
        .filter(Q(group__isnull=True) | Q(group__in=group_qs))
        .order_by("group__name", "name", "pk")
    )
    query = _clean_query(request)
    if query:
        templates_qs = templates_qs.filter(Q(name__icontains=query) | Q(description__icontains=query))
    return render(
        request,
        "library/manage_folder_templates.html",
        {
            "form": form,
            "templates": list(templates_qs),
            "editing": tpl,
            "query": query,
            "is_admin": is_admin,
        },
    )
