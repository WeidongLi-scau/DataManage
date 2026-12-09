from django import forms
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from .models import (
    ArchiveGroup,
    AuditLog,
    ExternalShareLink,
    GroupMembership,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialCollection,
    MaterialRelation,
    PersonalAccessToken,
    PublicationMetadata,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from .permissions import (
    RESTRICTED_SECURITY_ROLES,
    SENSITIVITY_SECRET,
    _material_in_secret_group,
    accessible_materials,
    can_assign_security_role,
    get_security_role,
    is_restricted_security_role,
    sync_group_membership_from_m2ms,
    sync_group_membership_m2ms,
)


def _collection_has_secret(obj) -> bool:
    if obj is None:
        return False
    return (
        obj.groups.filter(sensitivity=SENSITIVITY_SECRET).exists()
        or obj.materials.filter(
            Q(groups__sensitivity=SENSITIVITY_SECRET) | Q(folder__group__sensitivity=SENSITIVITY_SECRET)
        ).exists()
    )


def _upload_batch_has_secret(obj) -> bool:
    if obj is None:
        return False
    return (
        obj.items.filter(
            Q(material__groups__sensitivity=SENSITIVITY_SECRET)
            | Q(material__folder__group__sensitivity=SENSITIVITY_SECRET)
        ).exists()
        or obj.materials.filter(
            Q(groups__sensitivity=SENSITIVITY_SECRET) | Q(folder__group__sensitivity=SENSITIVITY_SECRET)
        ).exists()
    )


def _exclude_secret_material_rel(qs, *, rel_prefix: str = "material"):
    return qs.exclude(
        Exists(
            Material.groups.through.objects.filter(
                material_id=OuterRef(f"{rel_prefix}_id"),
                archivegroup__sensitivity=SENSITIVITY_SECRET,
            )
        )
    ).exclude(**{f"{rel_prefix}__folder__group__sensitivity": SENSITIVITY_SECRET})


class ArchiveGroupAdminForm(forms.ModelForm):
    class Meta:
        model = ArchiveGroup
        fields = (
            "name",
            "description",
            "sensitivity",
            "allow_external_share",
            "default_lifecycle_status",
            "members",
            "managers",
            "is_public",
            "allow_public_write",
            "is_active",
        )

    def clean(self):
        cleaned = super().clean()
        sensitivity = cleaned.get("sensitivity") or getattr(self.instance, "sensitivity", None)
        if sensitivity == SENSITIVITY_SECRET:
            cleaned["allow_external_share"] = False
            selected_uids = set()
            for field_name in ("members", "managers"):
                for user in cleaned.get(field_name) or []:
                    if getattr(user, "pk", None):
                        selected_uids.add(user.pk)
            if selected_uids:
                bad_users = list(
                    UserAccountState.objects.filter(
                        user_id__in=selected_uids,
                        security_role__in=RESTRICTED_SECURITY_ROLES,
                    )
                    .select_related("user")
                    .values_list("user__username", flat=True)
                )
                if bad_users:
                    raise ValidationError(
                        f"职责分离限制：系统运维员或安全审计员（{'、'.join(bad_users)}）不能加入或负责绝密分组。"
                    )
        return cleaned


@admin.register(ArchiveGroup)
class ArchiveGroupAdmin(admin.ModelAdmin):
    form = ArchiveGroupAdminForm
    list_display = (
        "name",
        "sensitivity",
        "allow_external_share",
        "is_public",
        "is_active",
        "member_count",
        "created_at",
    )
    list_filter = ("sensitivity", "allow_external_share", "is_public", "is_active")
    search_fields = ("name", "description", "members__username")
    filter_horizontal = ("members", "managers")

    def get_fields(self, request, obj=None):
        fields = ["name", "description", "sensitivity", "allow_external_share", "members", "managers", "is_active"]
        if obj and obj.is_public:
            fields.append("is_public")
        return fields

    def get_readonly_fields(self, request, obj=None):
        return ("is_public",) if obj and obj.is_public else ()

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            return qs.exclude(sensitivity=SENSITIVITY_SECRET)
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and obj.sensitivity == SENSITIVITY_SECRET and is_restricted_security_role(request.user):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.sensitivity == SENSITIVITY_SECRET and is_restricted_security_role(request.user):
            return False
        return super().has_change_permission(request, obj)

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        if db_field.name == "sensitivity" and is_restricted_security_role(request.user):
            kwargs["choices"] = [
                choice for choice in ArchiveGroup.Sensitivity.choices if choice[0] != SENSITIVITY_SECRET
            ]
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if obj.sensitivity == SENSITIVITY_SECRET and is_restricted_security_role(request.user):
            raise ValidationError("职责分离限制：系统运维员或安全审计员不能创建或管理绝密分组。")
        if obj.sensitivity == SENSITIVITY_SECRET:
            obj.allow_external_share = False
        super().save_model(request, obj, form, change)
        AuditLog.objects.create(
            actor=request.user,
            action="group.update" if change else "group.create",
            object_type="ArchiveGroup",
            object_id=str(obj.pk),
            details={
                "name": obj.name,
                "sensitivity": obj.sensitivity,
                "allow_external_share": obj.allow_external_share,
                "is_active": obj.is_active,
            },
        )

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        sync_group_membership_from_m2ms(form.instance)
        AuditLog.objects.create(
            actor=request.user,
            action="group.members.update",
            object_type="ArchiveGroup",
            object_id=str(form.instance.pk),
            details={
                "member_ids": list(form.instance.members.order_by("id").values_list("id", flat=True)),
                "manager_ids": list(form.instance.managers.order_by("id").values_list("id", flat=True)),
            },
        )

    @admin.display(description="成员数")
    def member_count(self, obj):
        return obj.members.count()


class GroupMembershipAdminForm(forms.ModelForm):
    class Meta:
        model = GroupMembership
        fields = ("user", "group", "role")

    def clean(self):
        cleaned = super().clean()
        group = cleaned.get("group")
        user = cleaned.get("user")
        if group is not None and user is not None and group.sensitivity == SENSITIVITY_SECRET:
            if is_restricted_security_role(user):
                raise ValidationError("职责分离限制：系统运维员或安全审计员不能加入绝密分组。")
        return cleaned


@admin.register(GroupMembership)
class GroupMembershipAdmin(admin.ModelAdmin):
    form = GroupMembershipAdminForm
    list_display = ("group", "user", "role", "updated_at")
    list_filter = ("role", ("group", admin.RelatedOnlyFieldListFilter))
    search_fields = ("user__username", "group__name")
    autocomplete_fields = ("user", "group")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            return qs.exclude(group__sensitivity=SENSITIVITY_SECRET)
        return qs

    def has_view_permission(self, request, obj=None):
        if (
            obj is not None
            and obj.group_id
            and obj.group.sensitivity == SENSITIVITY_SECRET
            and is_restricted_security_role(request.user)
        ):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if (
            obj is not None
            and obj.group_id
            and obj.group.sensitivity == SENSITIVITY_SECRET
            and is_restricted_security_role(request.user)
        ):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if (
            obj is not None
            and obj.group_id
            and obj.group.sensitivity == SENSITIVITY_SECRET
            and is_restricted_security_role(request.user)
        ):
            return False
        return super().has_delete_permission(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "group" and is_restricted_security_role(request.user):
            kwargs["queryset"] = ArchiveGroup.objects.exclude(sensitivity=SENSITIVITY_SECRET)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if (
            obj.group is not None
            and obj.group.sensitivity == SENSITIVITY_SECRET
            and is_restricted_security_role(request.user)
        ):
            raise ValidationError("职责分离限制：系统运维员或安全审计员不能管理绝密分组成员。")
        if obj.group is not None and obj.user is not None and obj.group.sensitivity == SENSITIVITY_SECRET:
            if is_restricted_security_role(obj.user):
                raise ValidationError("职责分离限制：系统运维员或安全审计员不能加入绝密分组。")
        old_group_id = None
        if change and obj.pk:
            old_group_id = GroupMembership.objects.filter(pk=obj.pk).values_list("group_id", flat=True).first()
        with transaction.atomic():
            super().save_model(request, obj, form, change)
            if old_group_id and old_group_id != obj.group_id:
                old_group = ArchiveGroup.objects.filter(pk=old_group_id).first()
                if old_group is not None:
                    sync_group_membership_m2ms(old_group)
            sync_group_membership_m2ms(obj.group)
            AuditLog.objects.create(
                actor=request.user,
                action="group.membership.update",
                object_type="GroupMembership",
                object_id=str(obj.pk),
                details={"group_id": obj.group_id, "user_id": obj.user_id, "role": obj.role},
            )

    def delete_model(self, request, obj):
        group = obj.group
        obj_pk = str(obj.pk)
        details = {"group_id": obj.group_id, "user_id": obj.user_id, "before_role": obj.role}
        with transaction.atomic():
            super().delete_model(request, obj)
            sync_group_membership_m2ms(group)
            AuditLog.objects.create(
                actor=request.user,
                action="group.membership.update",
                object_type="GroupMembership",
                object_id=obj_pk,
                details=details,
            )

    def delete_queryset(self, request, queryset):
        group_ids = list(queryset.values_list("group_id", flat=True).distinct())
        with transaction.atomic():
            super().delete_queryset(request, queryset)
            for grp in ArchiveGroup.objects.filter(pk__in=group_ids):
                sync_group_membership_m2ms(grp)


@admin.register(MaterialCategory)
class MaterialCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "sort_order", "description", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "description")

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        AuditLog.objects.create(
            actor=request.user,
            action="category.update" if change else "category.create",
            object_type="MaterialCategory",
            object_id=str(obj.pk),
            details={"name": obj.name, "is_active": obj.is_active},
        )


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "action", "object_type", "object_id")
    list_filter = ("action", "object_type")
    search_fields = ("actor__username", "object_id", "action")
    readonly_fields = ("actor", "action", "object_type", "object_id", "details", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class UserAccountStateInlineForm(forms.ModelForm):
    class Meta:
        model = UserAccountState
        fields = ("must_change_password", "onboarding_dismissed", "security_role")

    def clean(self):
        cleaned = super().clean()
        role = cleaned.get("security_role")
        user = getattr(self.instance, "user", None)
        if role in RESTRICTED_SECURITY_ROLES and user is not None and getattr(user, "pk", None):
            if self.is_bound and self.data and "username" in self.data:
                is_super = str(self.data.get("is_superuser", "")).strip().lower() in {"on", "true", "1", "yes"}
            else:
                is_super = bool(user.is_superuser)
            if is_super:
                raise ValidationError("职责分离限制：系统运维员或安全审计员不能持有超级管理员权限。")
            has_secret = (
                GroupMembership.objects.filter(user=user, group__sensitivity=SENSITIVITY_SECRET).exists()
                or user.archive_groups.filter(sensitivity=SENSITIVITY_SECRET).exists()
                or user.managed_archive_groups.filter(sensitivity=SENSITIVITY_SECRET).exists()
            )
            if has_secret:
                raise ValidationError("职责分离限制：系统运维员或安全审计员不能加入或负责绝密分组。")
        return cleaned


class UserAccountStateInline(admin.StackedInline):
    model = UserAccountState
    form = UserAccountStateInlineForm
    can_delete = False
    extra = 0

    def get_readonly_fields(self, request, obj=None):
        if not can_assign_security_role(request.user):
            return ("security_role",)
        return ()


class ManagedUserAdminForm(UserChangeForm):
    def clean(self):
        cleaned = super().clean()
        if cleaned.get("is_superuser"):
            submitted_roles = (
                [val for key, val in self.data.items() if key == "security_role" or key.endswith("-security_role")]
                if self.is_bound and self.data
                else []
            )
            if submitted_roles:
                if any(role in RESTRICTED_SECURITY_ROLES for role in submitted_roles):
                    raise ValidationError("职责分离限制：系统运维员或安全审计员不能持有超级管理员权限。")
            elif self.instance and getattr(self.instance, "pk", None) and is_restricted_security_role(self.instance):
                raise ValidationError("职责分离限制：系统运维员或安全审计员不能持有超级管理员权限。")
        return cleaned


class ManagedUserAdmin(DjangoUserAdmin):
    form = ManagedUserAdminForm
    inlines = (UserAccountStateInline,)
    list_display = (
        "username",
        "first_name",
        "last_name",
        "security_role_display",
        "is_active",
        "is_staff",
        "last_login",
    )
    list_filter = ("is_active", "is_staff", "account_state__security_role")

    @admin.display(description="安全职责")
    def security_role_display(self, obj):
        role = get_security_role(obj)
        return dict(UserAccountState.SecurityRole.choices).get(role, role)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if not can_assign_security_role(request.user) and "is_superuser" not in readonly:
            readonly.append("is_superuser")
        return tuple(readonly)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and obj.is_superuser:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if obj.pk and obj.is_superuser:
            submitted_roles = [
                val for key, val in request.POST.items() if key == "security_role" or key.endswith("-security_role")
            ]
            if submitted_roles:
                if any(role in RESTRICTED_SECURITY_ROLES for role in submitted_roles):
                    raise ValidationError("职责分离限制：系统运维员或安全审计员不能持有超级管理员权限。")
            elif is_restricted_security_role(obj):
                raise ValidationError("职责分离限制：系统运维员或安全审计员不能持有超级管理员权限。")
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if hasattr(obj, "_cached_security_role"):
            delattr(obj, "_cached_security_role")
        if obj.is_superuser and is_restricted_security_role(obj):
            raise ValidationError("职责分离限制：系统运维员或安全审计员不能持有超级管理员权限。")
        AuditLog.objects.create(
            actor=request.user,
            action="account.update" if change else "account.create",
            object_type="User",
            object_id=str(obj.pk),
            details={
                "username": obj.username,
                "is_active": obj.is_active,
                "is_staff": obj.is_staff,
                "security_role": get_security_role(obj),
            },
        )


admin.site.unregister(get_user_model())
admin.site.register(get_user_model(), ManagedUserAdmin)


@admin.register(MaterialCollection)
class MaterialCollectionAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "created_by", "created_at")
    list_filter = ("is_active", ("groups", admin.RelatedOnlyFieldListFilter))
    search_fields = ("name", "description")
    filter_horizontal = ("groups",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            secret_group_rel = MaterialCollection.groups.through.objects.filter(
                materialcollection_id=OuterRef("pk"),
                archivegroup__sensitivity=SENSITIVITY_SECRET,
            )
            secret_mat_rel = Material.collections.through.objects.filter(
                collection_id=OuterRef("pk"),
            ).filter(
                Q(material__groups__sensitivity=SENSITIVITY_SECRET)
                | Q(material__folder__group__sensitivity=SENSITIVITY_SECRET)
            )
            qs = qs.exclude(Exists(secret_group_rel)).exclude(Exists(secret_mat_rel))
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _collection_has_secret(obj):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _collection_has_secret(obj):
            return False
        return super().has_change_permission(request, obj)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "groups" and is_restricted_security_role(request.user):
            kwargs["queryset"] = ArchiveGroup.objects.exclude(sensitivity=SENSITIVITY_SECRET)
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Journal)
class JournalAdmin(admin.ModelAdmin):
    list_display = ("name", "abbreviation", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "abbreviation")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PublicationMetadata)
class PublicationMetadataAdmin(admin.ModelAdmin):
    list_display = ("material", "displayed_journal", "publication_year", "doi")
    search_fields = ("material__title", "authors", "journal_name", "journal__name", "doi")
    readonly_fields = ("material",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            return _exclude_secret_material_rel(qs, rel_prefix="material")
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_delete_permission(request, obj)

    @admin.display(description="期刊 / 来源")
    def displayed_journal(self, obj):
        return obj.displayed_journal


@admin.register(UploadBatch)
class UploadBatchAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "created_by", "created_at")
    readonly_fields = ("created_by", "created_at")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            secret_items = UploadBatchItem.objects.filter(batch_id=OuterRef("pk")).filter(
                Q(material__groups__sensitivity=SENSITIVITY_SECRET)
                | Q(material__folder__group__sensitivity=SENSITIVITY_SECRET)
            )
            secret_mats = Material.objects.filter(upload_batch_id=OuterRef("pk")).filter(
                Q(groups__sensitivity=SENSITIVITY_SECRET) | Q(folder__group__sensitivity=SENSITIVITY_SECRET)
            )
            qs = qs.exclude(Exists(secret_items)).exclude(Exists(secret_mats))
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _upload_batch_has_secret(obj):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _upload_batch_has_secret(obj):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StoredFile)
class StoredFileAdmin(admin.ModelAdmin):
    list_display = ("sha256", "file_size", "content_type", "created_at")
    search_fields = ("sha256",)
    readonly_fields = ("sha256", "file", "file_size", "content_type", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StarredMaterial)
class StarredMaterialAdmin(admin.ModelAdmin):
    list_display = ("user", "material", "created_at")
    search_fields = ("user__username", "material__title")
    raw_id_fields = ("user", "material")
    readonly_fields = ("created_at",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            return _exclude_secret_material_rel(qs, rel_prefix="material")
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_delete_permission(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "material" and is_restricted_security_role(request.user):
            kwargs["queryset"] = accessible_materials(request.user, include_deleted=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(RecentMaterialAccess)
class RecentMaterialAccessAdmin(admin.ModelAdmin):
    list_display = ("user", "material", "accessed_at")
    search_fields = ("user__username", "material__title")
    raw_id_fields = ("user", "material")
    readonly_fields = ("accessed_at",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            return _exclude_secret_material_rel(qs, rel_prefix="material")
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_delete_permission(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "material" and is_restricted_security_role(request.user):
            kwargs["queryset"] = accessible_materials(request.user, include_deleted=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(SavedFilter)
class SavedFilterAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "updated_at")
    search_fields = ("name", "user__username", "query_string")
    raw_id_fields = ("user",)
    readonly_fields = ("created_at", "updated_at")


@admin.register(MaterialAnnotation)
class MaterialAnnotationAdmin(admin.ModelAdmin):
    list_display = ("material", "version_number", "author", "created_at", "updated_at")
    search_fields = ("material__title", "author__username", "body")
    raw_id_fields = ("material", "version", "author", "edited_by")
    readonly_fields = ("created_at", "updated_at")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            return _exclude_secret_material_rel(qs, rel_prefix="material")
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_delete_permission(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "material" and is_restricted_security_role(request.user):
            kwargs["queryset"] = accessible_materials(request.user, include_deleted=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(MaterialRelation)
class MaterialRelationAdmin(admin.ModelAdmin):
    list_display = ("from_material", "relation_type", "to_material", "created_by", "created_at")
    list_filter = ("relation_type",)
    search_fields = ("from_material__title", "to_material__title", "created_by__username")
    raw_id_fields = ("from_material", "to_material", "created_by")
    readonly_fields = ("created_at",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            qs = _exclude_secret_material_rel(qs, rel_prefix="from_material")
            qs = _exclude_secret_material_rel(qs, rel_prefix="to_material")
        return qs

    def _has_secret_material(self, obj) -> bool:
        return bool(
            obj is not None
            and (_material_in_secret_group(obj.from_material) or _material_in_secret_group(obj.to_material))
        )

    def has_view_permission(self, request, obj=None):
        if is_restricted_security_role(request.user) and self._has_secret_material(obj):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if is_restricted_security_role(request.user) and self._has_secret_material(obj):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if is_restricted_security_role(request.user) and self._has_secret_material(obj):
            return False
        return super().has_delete_permission(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name in {"from_material", "to_material"} and is_restricted_security_role(request.user):
            kwargs["queryset"] = accessible_materials(request.user, include_deleted=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(PersonalAccessToken)
class PersonalAccessTokenAdmin(admin.ModelAdmin):
    list_display = ("name", "prefix", "user", "scopes", "expires_at", "revoked_at", "last_used_at", "created_at")
    list_filter = ("revoked_at", "created_at")
    search_fields = ("name", "prefix", "user__username")
    raw_id_fields = ("user",)
    filter_horizontal = ("allowed_groups",)
    readonly_fields = ("prefix", "token_hash", "last_used_at", "last_used_ip", "revoked_at", "created_at")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            secret_pat_rel = PersonalAccessToken.allowed_groups.through.objects.filter(
                personalaccesstoken_id=OuterRef("pk"),
                archivegroup__sensitivity=SENSITIVITY_SECRET,
            )
            qs = qs.exclude(Exists(secret_pat_rel))
        return qs

    def has_view_permission(self, request, obj=None):
        if (
            obj is not None
            and is_restricted_security_role(request.user)
            and obj.allowed_groups.filter(sensitivity=SENSITIVITY_SECRET).exists()
        ):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if (
            obj is not None
            and is_restricted_security_role(request.user)
            and obj.allowed_groups.filter(sensitivity=SENSITIVITY_SECRET).exists()
        ):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if (
            obj is not None
            and is_restricted_security_role(request.user)
            and obj.allowed_groups.filter(sensitivity=SENSITIVITY_SECRET).exists()
        ):
            return False
        return super().has_delete_permission(request, obj)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "allowed_groups" and is_restricted_security_role(request.user):
            kwargs["queryset"] = ArchiveGroup.objects.exclude(sensitivity=SENSITIVITY_SECRET)
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def has_add_permission(self, request):
        return False


@admin.register(ExternalShareLink)
class ExternalShareLinkAdmin(admin.ModelAdmin):
    list_display = ("token_prefix", "material", "created_by", "expires_at", "view_count", "max_views", "is_revoked")
    list_filter = ("is_revoked", "allow_download")
    search_fields = ("token_prefix", "label", "material__title", "created_by__username")
    readonly_fields = (
        "token_hash",
        "token_prefix",
        "passcode_hash",
        "view_count",
        "revoked_at",
        "revoked_by",
        "created_at",
        "last_accessed_at",
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if is_restricted_security_role(request.user):
            return _exclude_secret_material_rel(qs, rel_prefix="material")
        return qs

    def has_view_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and is_restricted_security_role(request.user) and _material_in_secret_group(obj.material):
            return False
        return super().has_delete_permission(request, obj)

    def has_add_permission(self, request):
        return False
