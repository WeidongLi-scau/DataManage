from decimal import Decimal, InvalidOperation
import json
import secrets
import shutil

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, Min, OuterRef, Prefetch, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Concat
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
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
    MaterialVersion,
    PersonalAccessToken,
    StoredFile,
    Tag,
    UserAccountState,
)
from ..permissions import (
    RESTRICTED_SECURITY_ROLES,
    SENSITIVITY_SECRET,
    accessible_materials,
    can_assign_security_role,
    can_manage_collection,
    can_manage_group_membership,
    can_transfer_group_ownership,
    can_view_audit_logs,
    get_security_role,
    is_auditor,
    is_restricted_security_role,
    is_unrestricted_staff,
    manageable_groups,
    managed_group_id_set,
    sync_group_membership_from_m2ms,
    sync_group_membership_m2ms,
    sync_user_group_memberships,
)
from ..services.audit import (
    AUDIT_ACTION_GROUP_LABELS,
    AUDIT_ACTION_GROUPS,
    AUDIT_ACTION_LABELS,
    AUDIT_EXPORT_MAX_ROWS,
    audit_csv_response,
    build_audit_diff,
    describe_audit_action,
    export_audit_logs_jsonl,
    filter_audit_logs,
    format_audit_details,
    scrub_sensitive_audit_value,
)
from ..services.exports import (
    bulk_metadata_template_response,
    parse_bulk_metadata_upload,
    preview_and_apply_bulk_metadata,
)
from ..services.journal_rankings import (
    MAX_JOURNAL_IMPORT_BYTES,
    detect_duplicate_journals,
    export_journals_csv_xlsx,
    import_journals_csv_xlsx,
    merge_journals,
    normalize_issn,
    sync_journals_from_builtin,
)
from ..services.material_ops import (
    BulkOrganizeError,
    BulkOrganizeValidationError,
    batch_transfer_material_ownership,
    manage_group_membership,
    rename_or_merge_tag,
)
from ..services.material_query import (
    CAS_PARTITION_FILTER_CHOICES,
    CAS_UNCLASSIFIED_SENTINEL,
    CCF_RANK_FILTER_CHOICES,
    CCF_UNCLASSIFIED_SENTINEL,
    PublicationFilterValidationError,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_cas_partition_input,
)
from ..services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul
from ._helpers import _audit, _call_audit, _call_enqueue_index_materials, collection_manager_view, staff_view
from .search import bump_facet_catalog_version


def _clean_query(request):
    return strip_nul(request.GET.get("q") or "").strip()[:120]


def _safe_reverse(viewname: str, fallback: str) -> str:
    try:
        return reverse(viewname)
    except NoReverseMatch:
        return fallback


def _user_audit_snapshot(target_user) -> dict:
    groups = list(target_user.archive_groups.order_by("pk").values_list("pk", "name"))
    return {
        "username": target_user.username,
        "first_name": target_user.first_name,
        "last_name": target_user.last_name,
        "email": target_user.email,
        "is_active": bool(target_user.is_active),
        "is_staff": bool(target_user.is_staff),
        "security_role": get_security_role(target_user),
        "archive_group_ids": [pk for pk, _ in groups],
        "archive_group_names": [name for _, name in groups],
    }


def _group_meta_snapshot(group_obj) -> dict:
    return {
        "name": group_obj.name,
        "description": group_obj.description,
        "default_lifecycle_status": group_obj.default_lifecycle_status or "",
        "sensitivity": getattr(group_obj, "sensitivity", ArchiveGroup.Sensitivity.NORMAL),
        "allow_external_share": bool(getattr(group_obj, "allow_external_share", True)),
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
        "aliases": list(journal_obj.aliases or []) if isinstance(journal_obj.aliases, list) else [],
        "cas_partition": journal_obj.cas_partition,
        "is_top": bool(journal_obj.is_top),
        "ccf_rank": journal_obj.ccf_rank,
        "impact_factor": str(journal_obj.impact_factor) if journal_obj.impact_factor is not None else "",
        "issn": journal_obj.issn,
        "ranking_source": journal_obj.ranking_source,
        "is_active": bool(journal_obj.is_active),
    }


_SENSITIVITY_NAME_KEYWORDS = (
    "机密",
    "绝密",
    "私密",
    "受限",
    "隐私",
    "内部",
    "confidential",
    "top secret",
    "secret",
    "restricted",
    "private",
    "internal",
)


def _has_sensitivity_name_mismatch(group) -> bool:
    if not group or getattr(group, "sensitivity", None) != ArchiveGroup.Sensitivity.NORMAL:
        return False
    lowered = (getattr(group, "name", "") or "").lower()
    return any(kw in lowered for kw in _SENSITIVITY_NAME_KEYWORDS)


@login_required
@never_cache
def management_home(request):
    is_admin = is_unrestricted_staff(request.user)
    managed_qs = ArchiveGroup.objects.none() if is_admin else manageable_groups(request.user)
    managed_group_count = 0 if is_admin else managed_qs.count()
    if not is_admin and managed_group_count == 0:
        raise Http404
    if is_admin:
        tag_count = (
            Material.tag_items.through.objects.filter(material__deleted_at__isnull=True)
            .values("tag_id")
            .distinct()
            .count()
        )
        folder_template_count = FolderTemplate.objects.filter(is_active=True).count()
        visible_version_q = Q(material__deleted_at__isnull=True) & (
            Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True)
        )
        ver_agg = MaterialVersion.objects.aggregate(
            oldest_pending=Min("created_at", filter=visible_version_q & Q(status=MaterialVersion.Status.PENDING)),
            failed_count=Count("pk", filter=visible_version_q & Q(status=MaterialVersion.Status.FAILED)),
            pending_count=Count(
                "pk",
                filter=visible_version_q
                & Q(status__in=[MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING]),
            ),
        )
        storage_bytes = int(StoredFile.objects.aggregate(total=Sum("file_size")).get("total") or 0)
        disk_free_bytes = None
        try:
            disk_free_bytes = shutil.disk_usage(settings.MEDIA_ROOT).free
        except OSError:
            disk_free_bytes = None
        system_health = {
            "search_mode": "Meilisearch" if getattr(settings, "MEILI_ENABLED", False) else "数据库检索",
            "queue_mode": "RQ 异步队列" if getattr(settings, "USE_RQ", False) else "同步处理",
            "storage_bytes": storage_bytes,
            "disk_free_bytes": disk_free_bytes,
            "oldest_pending": ver_agg["oldest_pending"],
            "pending_count": int(ver_agg.get("pending_count") or 0),
            "failed_count": int(ver_agg.get("failed_count") or 0),
        }
        context = {
            "is_admin": True,
            "user_count": get_user_model().objects.filter(is_active=True).count(),
            "group_count": ArchiveGroup.objects.filter(is_active=True).count(),
            "collection_count": MaterialCollection.objects.filter(is_active=True).count(),
            "category_count": MaterialCategory.objects.filter(is_active=True).count(),
            "journal_count": Journal.objects.filter(is_active=True).count(),
            "tag_count": tag_count,
            "folder_template_count": folder_template_count,
            "system_health": system_health,
        }
    else:
        base_pks = (
            accessible_materials(request.user).select_related(None).prefetch_related(None).defer(None).values("pk")
        )
        tag_count = (
            Material.tag_items.through.objects.filter(material_id__in=base_pks).values("tag_id").distinct().count()
        )
        folder_template_count = (
            FolderTemplate.objects.filter(is_active=True)
            .filter(Q(group__isnull=True) | Q(group__in=managed_qs))
            .count()
        )
        context = {
            "is_admin": False,
            "managed_group_count": managed_group_count,
            "tag_count": tag_count,
            "folder_template_count": folder_template_count,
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
    actor_can_assign_role = can_assign_security_role(request.user)
    actor_restricted = is_restricted_security_role(request.user)
    all_active_groups_qs = ArchiveGroup.objects.filter(is_active=True).order_by("name", "pk")
    all_active_groups = list(all_active_groups_qs)
    public_groups = [g for g in all_active_groups if g.is_public]
    if actor_restricted:
        private_groups = [g for g in all_active_groups if not g.is_public and g.sensitivity != SENSITIVITY_SECRET]
        groups = (
            ArchiveGroup.objects.filter(is_active=True, is_public=False)
            .exclude(sensitivity=SENSITIVITY_SECRET)
            .order_by("name")
        )
    else:
        private_groups = [g for g in all_active_groups if not g.is_public]
        groups = ArchiveGroup.objects.filter(is_active=True, is_public=False).order_by("name")
    credentials = None
    current_security_role = get_security_role(user) if user is not None else UserAccountState.SecurityRole.STANDARD
    submitted_security_role = current_security_role
    if request.method == "POST":
        before_user_map = _user_audit_snapshot(user) if user is not None else {}
        if user is not None:
            user_gms = list(
                GroupMembership.objects.filter(user=user, group__is_active=True)
                .select_related("group")
                .order_by("group__name", "group_id")
            )
            gm_by_gid = {gm.group_id: gm for gm in user_gms}
            old_member_group_ids = {
                gm.group_id for gm in user_gms if not gm.group.is_public and gm.role != GroupMembership.Role.MANAGER
            } | (
                set(user.archive_groups.filter(is_active=True, is_public=False).values_list("pk", flat=True))
                - set(gm_by_gid.keys())
            )
            mgr_gids = {gm.group_id for gm in user_gms if gm.role == GroupMembership.Role.MANAGER} | (
                set(user.managed_archive_groups.filter(is_active=True).values_list("pk", flat=True))
                - set(gm_by_gid.keys())
            )
            managed_group_objs = (
                list(ArchiveGroup.objects.filter(is_active=True, pk__in=mgr_gids).order_by("name", "pk"))
                if mgr_gids
                else []
            )
        else:
            old_member_group_ids = set()
            managed_group_objs = []
        form = (
            ManagedUserEditForm(
                request.POST, instance=user, group_queryset=groups, group_choices=private_groups, actor=request.user
            )
            if user
            else ManagedUserCreateForm(request.POST, group_queryset=groups, group_choices=private_groups)
        )
        raw_sec_role = strip_nul(request.POST.get("security_role") or "").strip()
        effective_security_role = current_security_role
        if "security_role" in request.POST and raw_sec_role != current_security_role:
            if not actor_can_assign_role:
                form.add_error(None, "只有标准超级管理员可以分配或修改安全职责角色。")
            elif raw_sec_role not in UserAccountState.SecurityRole.values:
                form.add_error(None, "无效的安全职责角色。")
            else:
                effective_security_role = raw_sec_role
        submitted_security_role = effective_security_role

        if form.is_valid():
            selected_groups_all = list(form.cleaned_data.get("archive_groups") or [])
            if user is not None:
                selected_groups_all += list(getattr(form, "_preserved_groups", []) or []) + managed_group_objs
            if effective_security_role in RESTRICTED_SECURITY_ROLES:
                if user is not None and user.is_superuser:
                    form.add_error(None, "职责分离限制：系统运维员或安全审计员不能持有超级管理员权限。")
                elif any(getattr(grp, "sensitivity", None) == SENSITIVITY_SECRET for grp in selected_groups_all):
                    form.add_error(None, "职责分离限制：系统运维员或安全审计员不能加入或负责绝密分组。")

        if form.is_valid():
            retained_managed_names = []
            was_active = before_user_map.get("is_active", True) if user_id else True
            with transaction.atomic():
                if user_id:
                    UserAccountState.objects.update_or_create(
                        user=user,
                        defaults={"security_role": effective_security_role},
                    )
                    user._cached_security_role = effective_security_role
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
                    UserAccountState.objects.create(user=user, security_role=effective_security_role)
                    user._cached_security_role = effective_security_role
                    sync_user_group_memberships(user, form.cleaned_data["archive_groups"])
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
            submitted_security_role = UserAccountState.SecurityRole.STANDARD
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
    users_qs = (
        user_model.objects.select_related("account_state")
        .prefetch_related(
            Prefetch("personal_access_tokens", queryset=active_pat_qs, to_attr="active_pat_list"),
        )
        .order_by("username", "pk")
    )
    if not request.user.is_superuser:
        users_qs = users_qs.filter(is_superuser=False)
    if role_filter == "staff":
        users_qs = users_qs.filter(Q(is_staff=True) | Q(is_superuser=True))
    elif role_filter == "manager":
        non_mgr_gm = GroupMembership.objects.filter(
            user_id=OuterRef("user_id"),
            group_id=OuterRef("archivegroup_id"),
        ).exclude(role=GroupMembership.Role.MANAGER)
        users_qs = users_qs.filter(
            Exists(
                GroupMembership.objects.filter(
                    user_id=OuterRef("pk"),
                    group__is_active=True,
                    role=GroupMembership.Role.MANAGER,
                )
            )
            | Exists(
                ArchiveGroup.managers.through.objects.filter(
                    user_id=OuterRef("pk"),
                    archivegroup__is_active=True,
                ).exclude(Exists(non_mgr_gm))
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
        gm_group_match = GroupMembership.objects.filter(
            user_id=OuterRef("pk"),
            group__is_active=True,
            group__name__icontains=query,
        )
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
            | Exists(gm_group_match)
            | Exists(member_group_match)
            | Exists(manager_group_match)
        )
    page_obj = Paginator(users_qs, 50).get_page(request.GET.get("page"))
    active_group_by_id = {g.pk: g for g in all_active_groups}
    all_active_group_ids = set(active_group_by_id.keys())
    listed_users = list(page_obj.object_list)
    listed_user_ids = [u.pk for u in listed_users]
    user_group_roles: dict[int, dict[int, str]] = {uid: {} for uid in listed_user_ids}
    if listed_user_ids and all_active_group_ids:
        legacy_mem_pairs: dict[int, set[int]] = {uid: set() for uid in listed_user_ids}
        legacy_mgr_pairs: dict[int, set[int]] = {uid: set() for uid in listed_user_ids}
        gm_qs = (
            GroupMembership.objects.filter(user_id__in=listed_user_ids, group_id__in=all_active_group_ids)
            .order_by()
            .values_list("user_id", "group_id", "role")
        )
        mem_qs = (
            ArchiveGroup.members.through.objects.filter(
                user_id__in=listed_user_ids, archivegroup_id__in=all_active_group_ids
            )
            .order_by()
            .annotate(_kind=Value("__m2m_member__"))
            .values_list("user_id", "archivegroup_id", "_kind")
        )
        mgr_qs = (
            ArchiveGroup.managers.through.objects.filter(
                user_id__in=listed_user_ids, archivegroup_id__in=all_active_group_ids
            )
            .order_by()
            .annotate(_kind=Value("__m2m_manager__"))
            .values_list("user_id", "archivegroup_id", "_kind")
        )
        for uid, gid, kind_or_role in gm_qs.union(mem_qs, mgr_qs, all=True):
            if kind_or_role == "__m2m_member__":
                legacy_mem_pairs[uid].add(gid)
            elif kind_or_role == "__m2m_manager__":
                legacy_mgr_pairs[uid].add(gid)
            else:
                user_group_roles[uid][gid] = kind_or_role
        for uid in listed_user_ids:
            roles_map = user_group_roles[uid]
            for gid in legacy_mgr_pairs[uid]:
                roles_map.setdefault(gid, GroupMembership.Role.MANAGER)
            for gid in legacy_mem_pairs[uid]:
                roles_map.setdefault(gid, GroupMembership.Role.CONTRIBUTOR)
    security_role_labels = dict(UserAccountState.SecurityRole.choices)
    non_secret_active_group_ids = {g.pk for g in all_active_groups if g.sensitivity != SENSITIVITY_SECRET}
    listed_by_pk = {}
    for listed_user in listed_users:
        listed_by_pk[listed_user.pk] = listed_user
        try:
            acct_state = listed_user.account_state
        except UserAccountState.DoesNotExist:
            acct_state = None
        listed_sec_role = acct_state.security_role if acct_state is not None else UserAccountState.SecurityRole.STANDARD
        listed_user.security_role = listed_sec_role
        listed_user.security_role_label = security_role_labels.get(listed_sec_role, "标准用户")
        roles_map = user_group_roles.get(listed_user.pk, {})
        managed_map = {
            gid: active_group_by_id[gid]
            for gid, role in roles_map.items()
            if role == GroupMembership.Role.MANAGER and gid in active_group_by_id
        }
        member_map = {
            gid: active_group_by_id[gid]
            for gid, role in roles_map.items()
            if role != GroupMembership.Role.MANAGER and gid in active_group_by_id
        }
        listed_user.active_managed_groups = sorted(managed_map.values(), key=lambda g: (g.name.casefold(), g.pk))
        listed_user.active_member_groups = sorted(member_map.values(), key=lambda g: (g.name.casefold(), g.pk))
        if not listed_user.is_active:
            listed_user.effective_access_status = "inactive"
            listed_user.effective_group_entries = []
            user_accessible_ids = set()
        elif listed_user.is_superuser or listed_user.is_staff:
            if listed_sec_role in RESTRICTED_SECURITY_ROLES:
                listed_user.effective_access_status = "staff_restricted"
                combined_restricted = {g.pk: g for g in public_groups}
                combined_restricted.update(member_map)
                combined_restricted.update(managed_map)
                combined_restricted = {
                    gid: g for gid, g in combined_restricted.items() if g.sensitivity != SENSITIVITY_SECRET
                }
                listed_user.effective_group_entries = [
                    {
                        "name": g.name,
                        "is_manager": False,
                        "is_public": g.is_public,
                    }
                    for g in sorted(
                        combined_restricted.values(),
                        key=lambda g: (not g.is_public, g.name.casefold(), g.pk),
                    )
                ]
                user_accessible_ids = set(combined_restricted.keys())
            else:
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
            if listed_sec_role in RESTRICTED_SECURITY_ROLES:
                combined = {gid: g for gid, g in combined.items() if g.sensitivity != SENSITIVITY_SECRET}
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
                    non_secret_active_group_ids
                    if (user.is_staff or user.is_superuser) and current_security_role in RESTRICTED_SECURITY_ROLES
                    else (
                        all_active_group_ids
                        if (user.is_staff or user.is_superuser)
                        else (
                            {g.pk for g in public_groups}
                            | set(
                                GroupMembership.objects.filter(user=user, group__is_active=True).values_list(
                                    "group_id", flat=True
                                )
                            )
                            | set(user.archive_groups.filter(is_active=True).values_list("pk", flat=True))
                            | set(user.managed_archive_groups.filter(is_active=True).values_list("pk", flat=True))
                        )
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
            "can_assign_security_role": actor_can_assign_role,
            "security_role_choices": UserAccountState.SecurityRole.choices,
            "editing_security_role": submitted_security_role,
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
    if is_auditor(request.user):
        raise Http404
    actor_restricted = is_restricted_security_role(request.user)
    group = get_object_or_404(ArchiveGroup, pk=group_id) if group_id else None
    if group is not None and actor_restricted and getattr(group, "sensitivity", None) == SENSITIVITY_SECRET:
        raise Http404
    if request.method == "POST" and request.POST.get("action") == "toggle_public_write":
        target_pk = (
            group.pk if group else parse_ascii_int(request.POST.get("group_id"), min_value=1, max_value=MAX_DB_INT32)
        )
        target_group = get_object_or_404(ArchiveGroup, pk=target_pk)
        if actor_restricted and getattr(target_group, "sensitivity", None) == SENSITIVITY_SECRET:
            raise Http404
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
    current_sensitivity = (
        getattr(group, "sensitivity", ArchiveGroup.Sensitivity.NORMAL)
        if group is not None
        else ArchiveGroup.Sensitivity.NORMAL
    )
    current_allow_external_share = bool(getattr(group, "allow_external_share", True)) if group is not None else True
    if request.method == "POST":
        if "sensitivity" in request.POST:
            raw_sensitivity = strip_nul(request.POST.get("sensitivity") or "").strip()
            if raw_sensitivity in ArchiveGroup.Sensitivity.values:
                current_sensitivity = raw_sensitivity
            else:
                form.add_error(None, "无效的分组密级设置。")
        if "allow_external_share_present" in request.POST or "allow_external_share" in request.POST:
            current_allow_external_share = request.POST.get("allow_external_share") in {"on", "true", "1", "yes"}
        if current_sensitivity == SENSITIVITY_SECRET:
            current_allow_external_share = False
            if actor_restricted:
                form.add_error(None, "职责分离限制：系统运维员或安全审计员不能创建或管理绝密分组。")

        if form.is_valid() and current_sensitivity == SENSITIVITY_SECRET and not (group and group.is_public):
            selected_uids = {u.pk for u in form.cleaned_data.get("members") or []} | {
                u.pk for u in form.cleaned_data.get("managers") or []
            }
            if selected_uids:
                restricted_states = list(
                    UserAccountState.objects.filter(
                        user_id__in=selected_uids,
                        security_role__in=RESTRICTED_SECURITY_ROLES,
                    )
                    .select_related("user")
                    .order_by("user__username")
                )
                if restricted_states:
                    bad_names = "、".join(st.user.username for st in restricted_states)
                    form.add_error(
                        None,
                        f"职责分离限制：系统运维员或安全审计员（{bad_names}）不能加入或负责绝密分组。",
                    )

    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save(commit=False)
            item.sensitivity = current_sensitivity
            item.allow_external_share = (
                False if current_sensitivity == SENSITIVITY_SECRET else current_allow_external_share
            )
            if group and group.is_public:
                item.is_public = True
                item.is_active = True
            item.save()
            if not (group and group.is_public):
                form.save_m2m()
                sync_group_membership_from_m2ms(item)
                sync_group_membership_m2ms(item)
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
    # Aggregate separately to avoid multiplying members by documents per group.
    material_counts = (
        Material.groups.through.objects.filter(archivegroup_id=OuterRef("pk"), material__deleted_at__isnull=True)
        .filter(Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True))
        .order_by()
        .values("archivegroup_id")
        .annotate(total=Count("pk"))
        .values("total")
    )
    member_counts = (
        ArchiveGroup.members.through.objects.filter(archivegroup_id=OuterRef("pk"))
        .order_by()
        .values("archivegroup_id")
        .annotate(total=Count("pk"))
        .values("total")
    )
    groups_qs = (
        ArchiveGroup.objects.annotate(
            member_count=Coalesce(Subquery(member_counts), 0),
            material_count=Coalesce(Subquery(material_counts), 0),
        )
        .prefetch_related("managers")
        .order_by("-is_public", "name", "pk")
    )
    if actor_restricted:
        groups_qs = groups_qs.exclude(sensitivity=SENSITIVITY_SECRET)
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
    sensitivity_labels = dict(ArchiveGroup.Sensitivity.choices)
    for grp_item in page_obj.object_list:
        grp_item.sensitivity_label = sensitivity_labels.get(
            getattr(grp_item, "sensitivity", ArchiveGroup.Sensitivity.NORMAL), "普通"
        )
        grp_item.sensitivity_name_mismatch = _has_sensitivity_name_mismatch(grp_item)
    mismatch_groups = [
        grp
        for grp in ArchiveGroup.objects.filter(sensitivity=ArchiveGroup.Sensitivity.NORMAL)
        .only("id", "name", "sensitivity")
        .order_by("name", "pk")
        if _has_sensitivity_name_mismatch(grp)
    ][:10]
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
            "editing_sensitivity_mismatch": _has_sensitivity_name_mismatch(group),
            "sensitivity_mismatch_groups": mismatch_groups,
            "sensitivity_choices": [
                choice
                for choice in ArchiveGroup.Sensitivity.choices
                if not (actor_restricted and choice[0] == SENSITIVITY_SECRET)
            ],
            "current_sensitivity": current_sensitivity,
            "current_allow_external_share": current_allow_external_share,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def group_membership_manage(request, group_id):
    from ..services.dashboard_team import annotate_member_assignments
    from ..services.task_responsibilities import active_tasks, pending_reassignment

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
    if group.sensitivity == SENSITIVITY_SECRET:
        add_candidates = add_candidates.exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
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
        .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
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
                target_member = add_form.cleaned_data["user"]
                try:
                    manage_group_membership(
                        request.user,
                        group,
                        target_member,
                        add_form.cleaned_data["role"],
                    )
                    messages.success(request, f"已更新成员 {target_member.username} 的分组角色。")
                    return redirect("group_membership_manage", group_id=group.pk)
                except (BulkOrganizeValidationError, BulkOrganizeError) as exc:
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
                except (BulkOrganizeValidationError, BulkOrganizeError) as exc:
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
    task_counts = dict(active_tasks(group).order_by().values_list("assignee_id").annotate(total=Count("pk")))
    outside = annotate_member_assignments(request.user, group, memberships)
    for membership in memberships:
        membership.material_count = upload_counts.get(membership.user_id, 0)
        membership.project_tasks = task_counts.get(membership.user_id, 0)
        membership.removal_message = (
            f"移出 @{membership.user.username} 将撤销其本组成员权限，历史上传资料保留。"
            f"页面加载时，该成员在本组的可见待办为项目任务 {membership.project_tasks} 项、"
            f"组会任务 {membership.meeting_tasks} 项、待审资料 {membership.reviews} 份。移出不会自动改派。"
        )

    return render(
        request,
        "library/group_members.html",
        {
            "group": group,
            "memberships": memberships,
            **outside,
            "role_choices": GroupMembership.Role.choices,
            "add_form": add_form,
            "transfer_form": transfer_form,
            "can_transfer": can_transfer,
            "total_group_materials": sum(upload_counts.values()),
            "pending_tasks": pending_reassignment(group).count() if task_counts else 0,
        },
    )


@collection_manager_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_collections(request, collection_id=None):
    actor_restricted = is_restricted_security_role(request.user)
    is_admin = is_unrestricted_staff(request.user)
    groups = manageable_groups(request.user)
    if actor_restricted:
        groups = groups.exclude(sensitivity=SENSITIVITY_SECRET)
    collection = None
    if collection_id:
        collection = get_object_or_404(MaterialCollection, pk=collection_id)
        if not can_manage_collection(request.user, collection):
            raise Http404
        if actor_restricted and collection.groups.filter(sensitivity=SENSITIVITY_SECRET).exists():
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
    if actor_restricted:
        form_groups = form_groups.exclude(sensitivity=SENSITIVITY_SECRET)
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
    if actor_restricted:
        collections_qs = collections_qs.exclude(groups__sensitivity=SENSITIVITY_SECRET)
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
    if is_restricted_security_role(request.user):
        raise Http404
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


def _filtered_journals_queryset(request):
    query = _clean_query(request)
    filter_mode = strip_nul(request.GET.get("filter") or "").strip().lower()
    if filter_mode not in {"", "unclassified"}:
        filter_mode = ""
    raw_cas = strip_nul(request.GET.get("cas_partition") or "").strip()
    raw_ccf = strip_nul(request.GET.get("ccf_rank") or "").strip()
    cas_filter = ""
    cas_variants: tuple[str, ...] = ()
    if raw_cas:
        try:
            cas_filter, cas_variants = normalize_cas_partition(raw_cas, allow_unclassified=True)
        except PublicationFilterValidationError:
            cas_filter = ""
            cas_variants = ()
    ccf_filter = ""
    if raw_ccf:
        try:
            ccf_filter = normalize_ccf_rank(raw_ccf, allow_unclassified=True)
        except PublicationFilterValidationError:
            ccf_filter = ""

    journals_qs = Journal.objects.order_by("name", "pk")
    if filter_mode == "unclassified":
        journals_qs = journals_qs.filter(Q(cas_partition="") | Q(ccf_rank=""))
    if cas_filter == CAS_UNCLASSIFIED_SENTINEL:
        journals_qs = journals_qs.filter(cas_partition="")
    elif cas_variants:
        cas_q = Q()
        for variant in cas_variants:
            cas_q |= Q(cas_partition__iexact=variant)
        journals_qs = journals_qs.filter(cas_q)
    if ccf_filter == CCF_UNCLASSIFIED_SENTINEL:
        journals_qs = journals_qs.filter(ccf_rank="")
    elif ccf_filter:
        journals_qs = journals_qs.filter(ccf_rank__iexact=ccf_filter)
    if query:
        journals_qs = journals_qs.filter(
            Q(name__icontains=query)
            | Q(abbreviation__icontains=query)
            | Q(cas_partition__icontains=query)
            | Q(ccf_rank__icontains=query)
            | Q(issn__icontains=query)
        )
    return journals_qs, {
        "query": query,
        "filter_mode": filter_mode,
        "cas_partition": cas_filter,
        "ccf_rank": ccf_filter,
    }


@staff_view
@never_cache
@require_http_methods(["GET", "POST"])
def manage_journals(request, journal_id=None):
    if is_restricted_security_role(request.user):
        raise Http404
    journal = get_object_or_404(Journal, pk=journal_id) if journal_id else None

    if request.method == "GET":
        export_fmt = strip_nul(request.GET.get("export") or "").strip().lower()
        if export_fmt in {"template", "csv", "xlsx"}:
            if export_fmt == "template":
                return export_journals_csv_xlsx(Journal.objects.none(), "template")
            export_qs, _ = _filtered_journals_queryset(request)
            return export_journals_csv_xlsx(export_qs, export_fmt)

    sync_preview = None
    import_preview = None
    import_token = ""
    import_overwrite = False
    form = JournalForm(None, instance=journal)

    if request.method == "POST":
        action = strip_nul(request.POST.get("action") or "").strip().lower()
        if action in {"sync_preview", "sync_apply"}:
            overwrite_existing = request.POST.get("overwrite_existing") in {"1", "on", "true", "yes"}
            merge_confs = request.POST.get("merge_conferences") in {"1", "on", "true", "yes"}
            if action == "sync_preview":
                sync_preview = sync_journals_from_builtin(
                    dry_run=True,
                    overwrite=overwrite_existing,
                    merge_conferences=merge_confs,
                    actor=request.user,
                    source_channel="web",
                )
            else:
                res = sync_journals_from_builtin(
                    dry_run=False,
                    overwrite=overwrite_existing,
                    merge_conferences=merge_confs,
                    actor=request.user,
                    source_channel="web",
                )
                messages.success(
                    request,
                    f"已完成离线分级库同步：新增 {res['created_count']} 项，补全 {res['updated_count']} 项，合并重复 {res['merged_count']} 组。",
                )
                return redirect("manage_journals")
        elif action in {"import_preview", "import_apply"}:
            import_overwrite = request.POST.get("overwrite_existing") in {"1", "on", "true", "yes"}
            upload_file = request.FILES.get("journal_file")
            staged_token = strip_nul(request.POST.get("import_token") or "").strip()
            cache_key = f"teaminfo:journal_import:{request.user.pk}:{staged_token}" if staged_token else ""
            if upload_file is None and cache_key:
                staged_payload = cache.get(cache_key)
                if isinstance(staged_payload, dict) and staged_payload.get("bytes") is not None:
                    upload_file = SimpleUploadedFile(
                        staged_payload.get("name") or "journals.csv",
                        staged_payload["bytes"],
                    )
            try:
                if action == "import_preview":
                    if upload_file is None:
                        raise ValueError("请选择要导入的 CSV 或 XLSX 文件。")
                    file_size = getattr(upload_file, "size", None)
                    if isinstance(file_size, int) and file_size > MAX_JOURNAL_IMPORT_BYTES:
                        raise ValueError("导入文件不能超过 5 MB。")
                    upload_file.seek(0)
                    raw_bytes = upload_file.read(MAX_JOURNAL_IMPORT_BYTES + 1)
                    if len(raw_bytes) > MAX_JOURNAL_IMPORT_BYTES:
                        raise ValueError("导入文件不能超过 5 MB。")
                    upload_file.seek(0)
                    import_preview = import_journals_csv_xlsx(
                        upload_file,
                        dry_run=True,
                        overwrite=import_overwrite,
                        actor=request.user,
                        source_channel="web",
                    )
                    if import_preview["error_count"] == 0 and (
                        import_preview["created_count"] or import_preview["updated_count"]
                    ):
                        import_token = secrets.token_urlsafe(16)
                        cache.set(
                            f"teaminfo:journal_import:{request.user.pk}:{import_token}",
                            {"name": getattr(upload_file, "name", "journals.csv"), "bytes": raw_bytes},
                            timeout=600,
                        )
                else:
                    if upload_file is None:
                        raise ValueError("导入会话已过期或未选择文件，请重新上传 CSV/XLSX 文件。")
                    res = import_journals_csv_xlsx(
                        upload_file,
                        dry_run=False,
                        overwrite=import_overwrite,
                        actor=request.user,
                        source_channel="web",
                    )
                    if cache_key:
                        cache.delete(cache_key)
                    if res["error_count"] > 0:
                        import_preview = res
                        messages.error(request, f"导入校验失败，共 {res['error_count']} 行存在错误，未写入任何数据。")
                    else:
                        messages.success(
                            request,
                            f"已完成期刊表格导入：新增 {res['created_count']} 项，更新 {res['updated_count']} 项。",
                        )
                        return redirect("manage_journals")
            except ValueError as exc:
                messages.error(request, str(exc))
        elif action == "merge_apply":
            target_pk = parse_ascii_int(request.POST.get("target_id"), min_value=1, max_value=MAX_DB_INT32)
            source_pks = []
            for raw_sid in request.POST.getlist("source_ids"):
                parsed_sid = parse_ascii_int(raw_sid, min_value=1, max_value=MAX_DB_INT32)
                if parsed_sid is not None and parsed_sid != target_pk:
                    source_pks.append(parsed_sid)
            if target_pk is None or not source_pks:
                messages.error(request, "请选择有效的目标期刊与至少一个待合并重复条目。")
            else:
                try:
                    res = merge_journals(target_pk, source_pks, actor=request.user, source_channel="web")
                    messages.success(
                        request,
                        f"已将 {len(res['merged_source_ids'])} 个重复条目合并至「{res['target_name']}」，同步重指 {res['repointed_publications']} 篇成果关联。",
                    )
                    return redirect("manage_journals")
                except (LookupError, ValueError) as exc:
                    messages.error(request, str(exc))
        elif action == "quick_edit":
            target_pk = parse_ascii_int(request.POST.get("journal_id"), min_value=1, max_value=MAX_DB_INT32)
            target_j = get_object_or_404(Journal, pk=target_pk)
            before_j = _journal_audit_snapshot(target_j)
            raw_cas = strip_nul(request.POST.get("cas_partition") or "").strip()
            raw_ccf = strip_nul(request.POST.get("ccf_rank") or "").strip()
            raw_if = strip_nul(request.POST.get("impact_factor") or "").strip()
            raw_issn = strip_nul(request.POST.get("issn") or "").strip()
            explicit_top = request.POST.get("is_top") in {"1", "on", "true", "yes"}
            try:
                cas_canon, parsed_top = parse_cas_partition_input(raw_cas, allow_bare_top=False)
                ccf_norm = normalize_ccf_rank(raw_ccf) if raw_ccf else ""
                if_val = None
                if raw_if:
                    parsed_if = Decimal(raw_if)
                    if not parsed_if.is_finite():
                        raise ValueError("影响因子必须是有效数值。")
                    if parsed_if < 0 or parsed_if >= Decimal("1000"):
                        raise ValueError("影响因子须在 0 到 999.999 之间。")
                    if_val = parsed_if.quantize(Decimal("0.001"))
            except (ValueError, InvalidOperation, PublicationFilterValidationError) as exc:
                messages.error(request, str(exc))
            else:
                with transaction.atomic():
                    locked_j = Journal.objects.select_for_update().get(pk=target_j.pk)
                    locked_j.cas_partition = cas_canon
                    locked_j.is_top = bool(explicit_top or parsed_top)
                    locked_j.ccf_rank = ccf_norm
                    locked_j.impact_factor = if_val
                    if "issn" in request.POST:
                        locked_j.issn = normalize_issn(raw_issn)[:32]
                    locked_j.ranking_updated_at = timezone.now()
                    if not (locked_j.ranking_source or "").strip():
                        locked_j.ranking_source = "手工维护"
                    locked_j.save()
                    after_j = _journal_audit_snapshot(locked_j)
                    AuditLog.objects.create(
                        actor=request.user,
                        action="journal.update",
                        object_type="Journal",
                        object_id=str(locked_j.pk),
                        details=scrub_sensitive_audit_value(
                            {"name": locked_j.name, **build_audit_diff(before_j, after_j)}
                        ),
                    )
                    material_ids = list(
                        Material.objects.filter(
                            deleted_at__isnull=True,
                            record_type=Material.RecordType.PUBLICATION,
                            publication__journal=locked_j,
                        ).values_list("pk", flat=True)
                    )
                    if material_ids:
                        transaction.on_commit(lambda ids=list(material_ids): _call_enqueue_index_materials(ids))
                messages.success(request, f"已更新期刊「{target_j.name}」分级指标。")
                return redirect("manage_journals")
        else:
            before_journal = _journal_audit_snapshot(journal) if journal else {}
            form = JournalForm(request.POST, instance=journal)
            if form.is_valid():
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
                    if journal and before_journal != after_journal:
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

    journals_qs, filter_state = _filtered_journals_queryset(request)
    all_journals_for_meta = list(Journal.objects.annotate(pub_count=Count("publications")).order_by("-is_active", "pk"))
    unclassified_count = sum(
        1 for j in all_journals_for_meta if not (j.cas_partition or "").strip() or not (j.ccf_rank or "").strip()
    )
    duplicate_clusters = detect_duplicate_journals(all_journals_for_meta)
    pub_counts = {j.pk: int(getattr(j, "pub_count", 0) or 0) for j in all_journals_for_meta}

    page_obj = Paginator(journals_qs, 50).get_page(request.GET.get("page"))
    for j in page_obj.object_list:
        j.pub_count = pub_counts.get(j.pk, 0)
        j.aliases_display = ", ".join(j.aliases) if isinstance(j.aliases, list) else ""

    filter_params = {}
    if filter_state["query"]:
        filter_params["q"] = filter_state["query"]
    if filter_state["filter_mode"]:
        filter_params["filter"] = filter_state["filter_mode"]
    if filter_state["cas_partition"]:
        filter_params["cas_partition"] = filter_state["cas_partition"]
    if filter_state["ccf_rank"]:
        filter_params["ccf_rank"] = filter_state["ccf_rank"]
    filter_query = urlencode(filter_params)

    return render(
        request,
        "library/manage_journals.html",
        {
            "form": form,
            "journals": page_obj,
            "page_obj": page_obj,
            "query": filter_state["query"],
            "filter_mode": filter_state["filter_mode"],
            "cas_partition_filter": filter_state["cas_partition"],
            "ccf_rank_filter": filter_state["ccf_rank"],
            "cas_partition_choices": CAS_PARTITION_FILTER_CHOICES,
            "ccf_rank_choices": CCF_RANK_FILTER_CHOICES,
            "filter_query": filter_query,
            "has_filters": bool(filter_params),
            "unclassified_count": unclassified_count,
            "duplicate_clusters": duplicate_clusters,
            "sync_preview": sync_preview,
            "import_preview": import_preview,
            "import_token": import_token,
            "import_overwrite": import_overwrite,
            "editing": journal,
        },
    )


def _extract_audit_filters(request) -> dict[str, str]:
    return {
        "actor": strip_nul(request.GET.get("actor", "")).strip(),
        "action": strip_nul(request.GET.get("action", "")).strip(),
        "source": strip_nul(request.GET.get("source", "")).strip(),
        "token_prefix": strip_nul(request.GET.get("token_prefix", "")).strip(),
        "remote_ip": strip_nul(request.GET.get("remote_ip", "")).strip(),
        "object_type": strip_nul(request.GET.get("object_type", "")).strip(),
        "object_id": strip_nul(request.GET.get("object_id", "")).strip(),
        "date_from": strip_nul(request.GET.get("date_from", "")).strip(),
        "date_to": strip_nul(request.GET.get("date_to", "")).strip(),
        "q": strip_nul(request.GET.get("q", "")).strip(),
    }


def _build_audit_export_response(request, queryset, active_filters, *, fmt: str):
    max_pk = AuditLog.objects.order_by("-pk").values_list("pk", flat=True).first()
    export_qs = queryset.filter(pk__lte=max_pk) if max_pk is not None else queryset.none()
    total_matching = export_qs.count()
    truncated = total_matching > AUDIT_EXPORT_MAX_ROWS
    export_count = min(total_matching, AUDIT_EXPORT_MAX_ROWS)
    _call_audit(
        _audit,
        request,
        "audit.export",
        None,
        format=fmt,
        count=export_count,
        total_matching=total_matching,
        truncated=truncated,
        filters={k: v for k, v in active_filters.items() if v},
    )
    if fmt == "jsonl":
        return export_audit_logs_jsonl(export_qs, truncated=truncated)
    return audit_csv_response(export_qs, truncated=truncated)


@login_required
@never_cache
@require_http_methods(["GET"])
def manage_audit(request):
    if not can_view_audit_logs(request.user):
        raise Http404
    queryset = filter_audit_logs(request.GET)
    active_filters = _extract_audit_filters(request)

    export_fmt = strip_nul(request.GET.get("format") or request.GET.get("export") or "").strip().lower()
    if export_fmt in {"csv", "jsonl"}:
        return _build_audit_export_response(request, queryset, active_filters, fmt=export_fmt)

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
    jsonl_export_query = urlencode([*filter_pairs, ("format", "jsonl")])
    export_base_url = _safe_reverse("manage_audit_export", "/manage/audit/export/")
    jsonl_export_url = f"?{jsonl_export_query}"

    actor_choices = get_user_model().objects.order_by("username").only("id", "username", "first_name", "last_name")
    db_actions = set(AuditLog.objects.order_by().values_list("action", flat=True).distinct())
    action_groups = [
        (key, AUDIT_ACTION_GROUP_LABELS[key], [(act, AUDIT_ACTION_LABELS.get(act, act)) for act in actions])
        for key, actions in AUDIT_ACTION_GROUPS.items()
    ]
    extra_actions = sorted(db_actions - set(AUDIT_ACTION_LABELS))
    export_truncated = paginator.count > AUDIT_EXPORT_MAX_ROWS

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
            "jsonl_export_query": jsonl_export_query,
            "jsonl_export_url": jsonl_export_url,
            "export_base_url": export_base_url,
            "export_truncated": export_truncated,
            "export_max_rows": AUDIT_EXPORT_MAX_ROWS,
            "actor_choices": actor_choices,
            "action_groups": action_groups,
            "extra_actions": extra_actions,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET"])
def manage_audit_export(request):
    if not can_view_audit_logs(request.user):
        raise Http404
    queryset = filter_audit_logs(request.GET)
    active_filters = _extract_audit_filters(request)
    raw_fmt = strip_nul(request.GET.get("format") or request.GET.get("export") or "jsonl").strip().lower()
    fmt = raw_fmt if raw_fmt in {"csv", "jsonl"} else "jsonl"
    return _build_audit_export_response(request, queryset, active_filters, fmt=fmt)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage_tags(request):
    is_admin = is_unrestricted_staff(request.user)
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
    base_pks = accessible_materials(request.user).select_related(None).prefetch_related(None).defer(None).values("pk")
    through_qs = Material.tag_items.through.objects.filter(material_id__in=base_pks)
    if query:
        through_qs = through_qs.filter(tag__name__icontains=query)
    tag_rows_qs = (
        through_qs.values("tag_id", "tag__name", "tag__slug")
        .annotate(material_count=Count("material_id", distinct=True))
        .order_by("-material_count", "tag__name", "tag_id")
    )
    paginator = Paginator(tag_rows_qs, 50)
    page_obj = paginator.get_page(request.GET.get("page"))
    tags = [
        {
            "id": row["tag_id"],
            "name": row["tag__name"],
            "slug": row["tag__slug"],
            "count": int(row["material_count"]),
        }
        for row in page_obj.object_list
    ]
    filter_query = urlencode({"q": query}) if query else ""
    return render(
        request,
        "library/manage_tags.html",
        {
            "tags": tags,
            "page_obj": page_obj,
            "filter_query": filter_query,
            "query": query,
            "is_admin": is_admin,
        },
    )


def _count_required_template_nodes(nodes) -> int:
    if not isinstance(nodes, list):
        return 0
    total = 0
    for entry in nodes:
        if isinstance(entry, dict):
            if entry.get("required"):
                total += 1
            total += _count_required_template_nodes(entry.get("children"))
        elif isinstance(entry, str):
            stripped = entry.strip()
            if stripped.startswith("*") or stripped.casefold().endswith(("[必交]", "[required]")):
                total += 1
    return total


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage_folder_templates(request, template_id=None):
    actor_restricted = is_restricted_security_role(request.user)
    is_admin = is_unrestricted_staff(request.user)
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
    if actor_restricted:
        group_qs = group_qs.exclude(sensitivity=SENSITIVITY_SECRET)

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
    template_list = list(templates_qs)
    for tpl_item in template_list:
        tpl_item.required_count = _count_required_template_nodes(tpl_item.structure_json)
    return render(
        request,
        "library/manage_folder_templates.html",
        {
            "form": form,
            "templates": template_list,
            "editing": tpl,
            "query": query,
            "is_admin": is_admin,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage_bulk_metadata(request):
    is_admin = is_unrestricted_staff(request.user)
    managed = manageable_groups(request.user)
    if not (is_admin or managed.exists()):
        raise Http404

    managed_ids = None if is_admin else set(managed.values_list("pk", flat=True))

    download_fmt = strip_nul(request.GET.get("download_template") or "").strip().lower()
    if download_fmt in {"csv", "xlsx"}:
        sample_qs = (
            accessible_materials(request.user)
            .select_related("category", "publication", "publication__journal", "assigned_reviewer")
            .prefetch_related("groups")
            .order_by("-updated_at", "-pk")
        )
        if not is_admin:
            sample_qs = sample_qs.filter(groups__id__in=managed_ids).distinct()
        return bulk_metadata_template_response(list(sample_qs[:200]), fmt=download_fmt)

    try:
        bulk_metadata_url = reverse("manage_bulk_metadata")
    except NoReverseMatch:
        bulk_metadata_url = "/manage/bulk-metadata/"

    atomic_checked = request.POST.get("atomic") in {"1", "true", "on", "yes"} if request.method == "POST" else False
    context = {
        "is_admin": is_admin,
        "bulk_metadata_url": bulk_metadata_url,
        "result": None,
        "error": "",
        "preview_payload_json": "",
        "uploaded_headers": [],
        "atomic_checked": atomic_checked,
    }
    response_status = 200

    if request.method == "POST":
        action = strip_nul(request.POST.get("action") or "").strip().lower()
        dry_run_raw = strip_nul(request.POST.get("dry_run") or "").strip().lower()
        is_confirm = action == "confirm"
        dry_run = False if (is_confirm or action == "apply" or dry_run_raw in {"0", "false", "no"}) else True

        rows = None
        if is_confirm:
            raw_payload = request.POST.get("payload_json") or ""
            try:
                loaded = json.loads(raw_payload)
                if not isinstance(loaded, list) or not loaded:
                    raise ValueError("待提交数据为空，请重新上传文件预检。")
                rows = loaded
            except (json.JSONDecodeError, ValueError) as exc:
                context["error"] = str(exc) if isinstance(exc, ValueError) else "预检数据格式无效，请重新上传。"
                response_status = 400
        else:
            uploaded_file = request.FILES.get("metadata_file")
            try:
                used_headers, rows = parse_bulk_metadata_upload(uploaded_file)
                context["uploaded_headers"] = used_headers
            except ValueError as exc:
                context["error"] = str(exc)
                response_status = 400

        if rows is not None:

            def _reindex(mids, version_ids=None):
                transaction.on_commit(
                    lambda m=list(mids), v=list(version_ids or []): _call_enqueue_index_materials(m, version_ids=v)
                )

            result = preview_and_apply_bulk_metadata(
                request.user,
                rows,
                dry_run=dry_run,
                enqueue_index_fn=_reindex,
                scope_group_ids=managed_ids,
                atomic_batch=atomic_checked,
            )
            context["result"] = result

            if dry_run:
                # Preserve original uploaded row inputs + captured expected_updated_at tokens for no-JS confirm
                token_by_row_num = {
                    r["row_num"]: r["expected_updated_at"] for r in result["rows"] if r.get("expected_updated_at")
                }
                confirm_rows = []
                for idx, orig in enumerate(rows, start=1):
                    rnum = int(orig.get("_row_num") or idx + 1)
                    row_copy = dict(orig)
                    if (
                        not strip_nul(str(row_copy.get("expected_updated_at") or "")).strip()
                        and rnum in token_by_row_num
                    ):
                        row_copy["expected_updated_at"] = token_by_row_num[rnum]
                    confirm_rows.append(row_copy)
                if any(r["status"] == "ready" for r in result["rows"]):
                    context["preview_payload_json"] = json.dumps(confirm_rows, ensure_ascii=False)
            else:
                if result.get("rolled_back"):
                    response_status = 409 if result["has_conflicts"] else 400
                    messages.error(
                        request,
                        f"全批原子提交已回滚：检测到 {result['error_count']} 条校验错误、{result['conflict_count']} 条并发冲突、{result['acl_error_count']} 条权限受限，所有行均未写入数据库。",
                    )
                else:
                    if result["updated_count"] > 0:
                        bump_facet_catalog_version()
                    if result["has_conflicts"]:
                        response_status = 409
                        messages.warning(
                            request,
                            f"已更新 {result['updated_count']} 份资料，但有 {result['conflict_count']} 份因并发冲突未更新。",
                        )
                    elif result["error_count"] or result["acl_error_count"]:
                        messages.warning(
                            request,
                            f"已完成批量更新：成功 {result['updated_count']} 份，错误/受限 {result['error_count'] + result['acl_error_count']} 份。",
                        )
                    else:
                        messages.success(request, f"已完成批量元数据更新，共更新 {result['updated_count']} 份资料。")

    return render(request, "library/manage_bulk_metadata.html", context, status=response_status)
