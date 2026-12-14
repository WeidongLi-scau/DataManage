import ipaddress
import re

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm, UsernameField
from django.db import transaction
from django.db.models import Q
from django.forms.models import ModelChoiceIteratorValue
from django.utils import timezone
from django.utils.html import format_html

from .models import (
    ArchiveGroup,
    Folder,
    FolderTemplate,
    GroupMembership,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialLifecycleStatus,
    PersonalAccessToken,
    PublicationMetadata,
)
from .permissions import accessible_groups, sync_user_group_memberships
from .services.folders import _parse_template_node_name, _parse_template_nodes
from .services.material_ops import (
    MAX_VERSION_CHANGE_NOTE_LENGTH,
    MAX_VERSION_LABEL_LENGTH,
    normalize_version_notes,
)
from .services.material_query import parse_cas_partition_input
from .services.validation import MAX_DB_INT16, MAX_DB_INT32, MAX_DB_INT64, parse_ascii_int, strip_nul


def _pk_max_value(queryset):
    if queryset is None:
        return MAX_DB_INT64
    pk_field = queryset.model._meta.pk
    internal_type = pk_field.get_internal_type() if pk_field is not None else ""
    if internal_type in {"AutoField", "IntegerField"}:
        return MAX_DB_INT32
    if internal_type in {"SmallAutoField", "SmallIntegerField"}:
        return MAX_DB_INT16
    return MAX_DB_INT64


def _strip_cleaned_strings(cleaned: dict) -> dict:
    for key, value in list(cleaned.items()):
        if isinstance(value, str):
            cleaned[key] = strip_nul(value)
    return cleaned


def _format_reviewer_label(user) -> str:
    first = (getattr(user, "first_name", "") or "").strip()
    last = (getattr(user, "last_name", "") or "").strip()
    username = (getattr(user, "username", "") or "").strip()
    full_raw = f"{last}{first}"
    if full_raw:
        if any("\u4e00" <= ch <= "\u9fff" for ch in full_raw):
            name_part = full_raw
        else:
            name_part = " ".join(p for p in (first, last) if p)
        return f"{name_part} ({username})" if username else name_part
    return username


class BoundedModelChoiceField(forms.ModelChoiceField):
    def to_python(self, value):
        if value in self.empty_values:
            return None
        if not self.to_field_name:
            raw_pk = value.pk if (self.queryset is not None and isinstance(value, self.queryset.model)) else value
            if isinstance(raw_pk, bool) or not isinstance(raw_pk, (int, str)):
                raise forms.ValidationError(
                    self.error_messages["invalid_choice"],
                    code="invalid_choice",
                    params={"value": value},
                )
            self.validate_no_null_characters(raw_pk)
            parsed_pk = parse_ascii_int(raw_pk, min_value=1, max_value=_pk_max_value(self.queryset))
            if parsed_pk is None:
                raise forms.ValidationError(
                    self.error_messages["invalid_choice"],
                    code="invalid_choice",
                    params={"value": value},
                )
            value = parsed_pk
        else:
            self.validate_no_null_characters(value)
        return super().to_python(value)


class BoundedModelMultipleChoiceField(forms.ModelMultipleChoiceField):
    def _check_values(self, value):
        if not self.to_field_name:
            try:
                unique_values = frozenset(value)
            except TypeError as exc:
                raise forms.ValidationError(
                    self.error_messages["invalid_list"],
                    code="invalid_list",
                ) from exc
            max_pk = _pk_max_value(self.queryset)
            normalized = []
            for pk in unique_values:
                raw_pk = pk.pk if (self.queryset is not None and isinstance(pk, self.queryset.model)) else pk
                if isinstance(raw_pk, bool) or not isinstance(raw_pk, (int, str)):
                    raise forms.ValidationError(
                        self.error_messages["invalid_pk_value"],
                        code="invalid_pk_value",
                        params={"pk": raw_pk},
                    )
                self.validate_no_null_characters(raw_pk)
                parsed_pk = parse_ascii_int(raw_pk, min_value=1, max_value=max_pk)
                if parsed_pk is None:
                    raise forms.ValidationError(
                        self.error_messages["invalid_pk_value"],
                        code="invalid_pk_value",
                        params={"pk": pk},
                    )
                normalized.append(parsed_pk)
            value = normalized
        return super()._check_values(value)


class LoginForm(forms.Form):
    username = forms.CharField(
        label="用户名",
        max_length=150,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "username",
                "autocorrect": "off",
                "autocapitalize": "none",
                "spellcheck": "false",
                "enterkeyhint": "next",
            }
        ),
    )
    password = forms.CharField(
        label="密码",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "current-password",
                "enterkeyhint": "done",
            }
        ),
    )

    def clean(self):
        return _strip_cleaned_strings(super().clean())


class MaterialFieldsMixin:
    def clean(self):
        return _strip_cleaned_strings(super().clean())

    def configure_material_fields(
        self, *, group_queryset, collection_queryset, include_groups=True, category_id=None, journal_id=None
    ):
        category_q = Q(is_active=True) | Q(pk=category_id) if category_id else Q(is_active=True)
        journal_q = Q(is_active=True) | Q(pk=journal_id) if journal_id else Q(is_active=True)
        self.fields["category"].queryset = MaterialCategory.objects.filter(category_q)
        self.fields["groups"].queryset = group_queryset
        self.fields["collections"].queryset = collection_queryset
        self.fields["journal"].queryset = Journal.objects.filter(journal_q)
        if not include_groups:
            self.fields.pop("groups")
        else:
            self.fields["groups"].label_from_instance = lambda grp: format_html(
                '<span>{}</span> <span class="acl-badge {}">{}</span>',
                grp.name,
                "is-public" if grp.is_public else "is-private",
                "公开" if grp.is_public else "受限私有",
            )


class UploadMetadataForm(MaterialFieldsMixin, forms.Form):
    record_type = forms.ChoiceField(label="资料类型", choices=Material.RecordType.choices)
    title = forms.CharField(
        label="标题（选择文件后可逐个编辑）", max_length=255, required=False, widget=forms.Textarea(attrs={"rows": 2})
    )
    description = forms.CharField(label="资料说明", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    category = BoundedModelChoiceField(
        label="分类", queryset=MaterialCategory.objects.none(), required=False, empty_label="未分类"
    )
    tags = forms.CharField(label="标签（逗号分隔）", max_length=500, required=False)
    document_date = forms.DateField(label="资料日期", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    version_label = forms.CharField(
        label="版本标签（选填）",
        max_length=MAX_VERSION_LABEL_LENGTH,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "例如：初稿、投稿版、R1返修（最多 64 字）"}),
    )
    change_note = forms.CharField(
        label="版本说明（选填）",
        max_length=MAX_VERSION_CHANGE_NOTE_LENGTH,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "记录本版本更新说明（最多 300 字）"}),
    )
    groups = BoundedModelMultipleChoiceField(
        label="所属项目/课题组",
        queryset=ArchiveGroup.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": "请至少选择一个所属项目/课题组。"},
    )
    collections = BoundedModelMultipleChoiceField(
        label="专题合集",
        queryset=MaterialCollection.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    bibtex_raw = forms.CharField(label="BibTeX", required=False, widget=forms.Textarea(attrs={"rows": 5}))
    authors = forms.CharField(label="作者", required=False, widget=forms.Textarea(attrs={"rows": 2}))
    author_role = forms.ChoiceField(
        label="署名角色",
        choices=[("", "未标注 / 合作作者"), *PublicationMetadata.AuthorRole.choices],
        required=False,
    )
    corresponding_authors = forms.CharField(
        label="通讯作者",
        max_length=500,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "如有，填通讯作者姓名（多位可用分号分隔）"}),
    )
    publication_date = forms.DateField(label="发表日期", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    publication_year = forms.IntegerField(label="发表年份", required=False, min_value=1500, max_value=2200)
    publication_month = forms.TypedChoiceField(
        label="发表月份",
        choices=[("", "未填写")] + [(str(month), f"{month:02d} 月") for month in range(1, 13)],
        coerce=lambda value: int(value) if value else None,
        required=False,
    )
    journal = BoundedModelChoiceField(
        label="期刊目录匹配项", queryset=Journal.objects.none(), required=False, widget=forms.HiddenInput
    )
    journal_name = forms.CharField(
        label="期刊 / 来源名称",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"list": "journal-options", "autocomplete": "off", "data-journal-name": ""}),
    )
    volume = forms.CharField(label="卷", max_length=80, required=False)
    issue = forms.CharField(label="期", max_length=80, required=False)
    pages = forms.CharField(label="页码", max_length=120, required=False)
    doi = forms.CharField(label="DOI", max_length=255, required=False)
    url = forms.URLField(label="成果链接", max_length=500, required=False, assume_scheme="https")
    lifecycle_status = forms.ChoiceField(
        label="生命周期状态（选填）",
        choices=[("", "按分组默认（默认草稿）"), *Material.LifecycleStatus.choices],
        required=False,
    )
    assigned_reviewer = BoundedModelChoiceField(
        label="指派审阅人（选填）",
        queryset=get_user_model().objects.none(),
        required=False,
        empty_label="暂不指定",
    )
    due_date = forms.DateField(
        label="审阅截止日期（选填）",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    due_note = forms.CharField(
        label="审阅备注（选填）",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "例如：请核对实验参数与附图数据"}),
    )

    def __init__(
        self,
        *args,
        group_queryset=None,
        collection_queryset=None,
        reviewer_queryset=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.configure_material_fields(
            group_queryset=group_queryset or ArchiveGroup.objects.none(),
            collection_queryset=collection_queryset or MaterialCollection.objects.none(),
        )
        self.fields["assigned_reviewer"].queryset = (
            reviewer_queryset if reviewer_queryset is not None else get_user_model().objects.none()
        )
        self.fields["assigned_reviewer"].label_from_instance = _format_reviewer_label

    def clean(self):
        cleaned = super().clean()
        try:
            note, label = normalize_version_notes(
                cleaned.get("change_note", ""),
                cleaned.get("version_label", ""),
            )
            cleaned["change_note"] = note
            cleaned["version_label"] = label
        except forms.ValidationError as exc:
            for field, msgs in exc.message_dict.items():
                for msg in msgs:
                    self.add_error(field if field in self.fields else None, msg)
        return cleaned


class VersionNotesForm(forms.Form):
    version_label = forms.CharField(
        label="版本标签（选填）",
        max_length=MAX_VERSION_LABEL_LENGTH,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "例如：投稿版、R1返修（最多 64 字）"}),
    )
    change_note = forms.CharField(
        label="版本说明（选填）",
        max_length=MAX_VERSION_CHANGE_NOTE_LENGTH,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "例如：补充实验数据与格式校对（最多 300 字）"}),
    )

    def clean(self):
        cleaned = _strip_cleaned_strings(super().clean())
        try:
            note, label = normalize_version_notes(
                cleaned.get("change_note", ""),
                cleaned.get("version_label", ""),
            )
            cleaned["change_note"] = note
            cleaned["version_label"] = label
        except forms.ValidationError as exc:
            for field, msgs in exc.message_dict.items():
                for msg in msgs:
                    self.add_error(field if field in self.fields else None, msg)
        return cleaned


class BulkOrganizeForm(forms.Form):
    TAGS_MODE_CHOICES = (
        ("", "不修改标签"),
        ("add", "追加标签"),
        ("remove", "移除指定标签"),
        ("overwrite", "覆盖全部标签"),
    )
    GROUPS_MODE_CHOICES = (
        ("", "不修改项目授权"),
        ("add", "增加项目授权"),
        ("remove", "移除项目授权"),
        ("set", "覆盖项目授权"),
    )

    tags_mode = forms.ChoiceField(label="标签操作", choices=TAGS_MODE_CHOICES, required=False)
    tags_value = forms.CharField(
        label="标签内容（逗号分隔）",
        max_length=500,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "多个标签用逗号分隔"}),
    )
    record_type = forms.ChoiceField(
        label="资料类型",
        choices=[("", "不修改"), *Material.RecordType.choices],
        required=False,
    )
    document_date = forms.DateField(
        label="资料日期",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    clear_document_date = forms.BooleanField(label="清空资料日期", required=False)
    category = forms.ChoiceField(label="分类", choices=[("", "不修改")], required=False)
    folder_id = BoundedModelChoiceField(
        label="移动到目录",
        queryset=Folder.objects.none(),
        required=False,
        empty_label="不移动目录",
    )
    groups_mode = forms.ChoiceField(label="项目授权操作", choices=GROUPS_MODE_CHOICES, required=False)
    group_ids = BoundedModelMultipleChoiceField(
        label="目标项目/课题组",
        queryset=ArchiveGroup.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    add_collection_ids = BoundedModelMultipleChoiceField(
        label="加入专题合集",
        queryset=MaterialCollection.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    remove_collection_ids = BoundedModelMultipleChoiceField(
        label="移出专题合集",
        queryset=MaterialCollection.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    authorization_confirmed = forms.BooleanField(
        label="如包含跨项目移动，确认将原项目授权替换为目标项目并清除不兼容的专题合集",
        required=False,
    )
    lifecycle_status = forms.ChoiceField(
        label="生命周期状态",
        choices=[("", "不修改"), *Material.LifecycleStatus.choices],
        required=False,
    )
    assigned_reviewer = BoundedModelChoiceField(
        label="指派审阅人",
        queryset=get_user_model().objects.none(),
        required=False,
        empty_label="不修改审阅人",
    )
    clear_assigned_reviewer = forms.BooleanField(label="清空指派审阅人", required=False)
    due_date = forms.DateField(
        label="审阅截止日期",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    clear_due_date = forms.BooleanField(label="清空审阅截止日期", required=False)
    due_note = forms.CharField(
        label="审阅备注",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "例如：请核对实验参数与数据完整性"}),
    )
    clear_due_note = forms.BooleanField(label="清空审阅备注", required=False)
    expected_updated_ats = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(
        self,
        *args,
        category_queryset=None,
        folder_queryset=None,
        group_queryset=None,
        collection_queryset=None,
        reviewer_queryset=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        cats = list(category_queryset) if category_queryset is not None else []
        self.fields["category"].choices = [
            ("", "不修改"),
            ("__clear__", "设为未分类"),
            *((str(c.pk), c.name) for c in cats),
        ]
        self.fields["folder_id"].queryset = folder_queryset if folder_queryset is not None else Folder.objects.none()
        self.fields["folder_id"].label_from_instance = lambda fld: (
            f"{fld.group.name} / {getattr(fld, 'display_path', fld.name)}"
        )
        self.fields["group_ids"].queryset = (
            group_queryset if group_queryset is not None else ArchiveGroup.objects.none()
        )
        col_qs = collection_queryset if collection_queryset is not None else MaterialCollection.objects.none()
        self.fields["add_collection_ids"].queryset = col_qs
        self.fields["remove_collection_ids"].queryset = col_qs
        self.fields["assigned_reviewer"].queryset = (
            reviewer_queryset if reviewer_queryset is not None else get_user_model().objects.none()
        )
        self.fields["assigned_reviewer"].label_from_instance = _format_reviewer_label

    def clean_expected_updated_ats(self):
        import json

        raw = strip_nul(self.cleaned_data.get("expected_updated_ats") or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise forms.ValidationError("并发版本令牌格式无效。") from exc
        if not isinstance(parsed, dict):
            raise forms.ValidationError("并发版本令牌格式无效。")
        tokens: dict[int, str] = {}
        for k, v in parsed.items():
            mid = parse_ascii_int(str(k), min_value=1, max_value=_pk_max_value(Material.objects.all()))
            if mid is None:
                raise forms.ValidationError("并发版本令牌包含无效资料 ID。")
            tokens[mid] = strip_nul(str(v or "")).strip()
        return tokens

    def clean(self):
        cleaned = _strip_cleaned_strings(super().clean())
        tags_mode = cleaned.get("tags_mode") or ""
        tags_val = (cleaned.get("tags_value") or "").strip()
        if tags_mode in {"add", "remove"} and not tags_val:
            self.add_error("tags_value", "追加或移除标签时，请填写标签内容。")
        groups_mode = cleaned.get("groups_mode") or ""
        selected_groups = cleaned.get("group_ids")
        if groups_mode and not selected_groups:
            self.add_error("group_ids", "已选择项目授权操作，请至少勾选一个项目组。")
        if cleaned.get("clear_document_date") and cleaned.get("document_date"):
            self.add_error("document_date", "不能同时填写新资料日期并勾选清空。")
        if cleaned.get("clear_assigned_reviewer") and cleaned.get("assigned_reviewer"):
            self.add_error("assigned_reviewer", "不能同时指派审阅人并勾选清空。")
        if cleaned.get("clear_due_date") and cleaned.get("due_date"):
            self.add_error("due_date", "不能同时填写新审阅截止日期并勾选清空。")
        if cleaned.get("clear_due_note") and (cleaned.get("due_note") or "").strip():
            self.add_error("due_note", "不能同时填写新审阅备注并勾选清空。")
        add_cols = (
            set(cleaned.get("add_collection_ids").values_list("pk", flat=True))
            if cleaned.get("add_collection_ids")
            else set()
        )
        rem_cols = (
            set(cleaned.get("remove_collection_ids").values_list("pk", flat=True))
            if cleaned.get("remove_collection_ids")
            else set()
        )
        if add_cols & rem_cols:
            self.add_error("remove_collection_ids", "同一专题合集不能同时加入和移出。")
        return cleaned


class MaterialMetadataForm(MaterialFieldsMixin, forms.Form):
    record_type = forms.ChoiceField(label="资料类型", choices=Material.RecordType.choices)
    title = forms.CharField(label="标题", max_length=255)
    description = forms.CharField(label="资料说明", required=False, widget=forms.Textarea(attrs={"rows": 4}))
    category = BoundedModelChoiceField(
        label="分类", queryset=MaterialCategory.objects.none(), required=False, empty_label="未分类"
    )
    tags = forms.CharField(label="标签（逗号分隔）", max_length=500, required=False)
    document_date = forms.DateField(label="资料日期", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    version_label = forms.CharField(
        label="版本标签（选填）",
        max_length=MAX_VERSION_LABEL_LENGTH,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "例如：初稿、投稿版、R1返修（最多 64 字）"}),
    )
    change_note = forms.CharField(
        label="版本说明（选填）",
        max_length=MAX_VERSION_CHANGE_NOTE_LENGTH,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "记录本版本更新说明（最多 300 字）"}),
    )
    groups = BoundedModelMultipleChoiceField(
        label="所属项目/课题组",
        queryset=ArchiveGroup.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )
    collections = BoundedModelMultipleChoiceField(
        label="专题合集",
        queryset=MaterialCollection.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    bibtex_raw = forms.CharField(label="BibTeX", required=False, widget=forms.Textarea(attrs={"rows": 5}))
    authors = forms.CharField(label="作者", required=False, widget=forms.Textarea(attrs={"rows": 2}))
    author_role = forms.ChoiceField(
        label="署名角色",
        choices=[("", "未标注 / 合作作者"), *PublicationMetadata.AuthorRole.choices],
        required=False,
    )
    corresponding_authors = forms.CharField(
        label="通讯作者",
        max_length=500,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "如有，填通讯作者姓名（多位可用分号分隔）"}),
    )
    publication_date = forms.DateField(label="发表日期", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    publication_year = forms.IntegerField(label="发表年份", required=False, min_value=1500, max_value=2200)
    publication_month = forms.TypedChoiceField(
        label="发表月份",
        choices=[("", "未填写")] + [(str(month), f"{month:02d} 月") for month in range(1, 13)],
        coerce=lambda value: int(value) if value else None,
        required=False,
    )
    journal = BoundedModelChoiceField(
        label="期刊目录匹配项", queryset=Journal.objects.none(), required=False, widget=forms.HiddenInput
    )
    journal_name = forms.CharField(
        label="期刊 / 来源名称",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"list": "journal-options", "autocomplete": "off", "data-journal-name": ""}),
    )
    volume = forms.CharField(label="卷", max_length=80, required=False)
    issue = forms.CharField(label="期", max_length=80, required=False)
    pages = forms.CharField(label="页码", max_length=120, required=False)
    doi = forms.CharField(label="DOI", max_length=255, required=False)
    url = forms.URLField(label="成果链接", max_length=500, required=False, assume_scheme="https")
    lifecycle_status = forms.ChoiceField(
        label="生命周期状态（选填）",
        choices=[("", "按分组默认（默认草稿）"), *Material.LifecycleStatus.choices],
        required=False,
    )
    assigned_reviewer = BoundedModelChoiceField(
        label="指派审阅人（选填）",
        queryset=get_user_model().objects.none(),
        required=False,
        empty_label="暂不指定",
    )
    due_date = forms.DateField(
        label="审阅截止日期（选填）",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    due_note = forms.CharField(
        label="审阅备注（选填）",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "例如：请核对实验参数与附图数据"}),
    )

    def __init__(
        self,
        *args,
        group_queryset=None,
        collection_queryset=None,
        include_groups=True,
        category_id=None,
        journal_id=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.configure_material_fields(
            group_queryset=group_queryset if group_queryset is not None else ArchiveGroup.objects.none(),
            collection_queryset=collection_queryset
            if collection_queryset is not None
            else MaterialCollection.objects.none(),
            include_groups=include_groups,
            category_id=category_id,
            journal_id=journal_id,
        )


class MaterialCollectionForm(forms.Form):
    name = forms.CharField(label="合集名称", max_length=160)
    description = forms.CharField(
        label="合集说明", max_length=500, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    is_personal = forms.BooleanField(
        label="设为个人私密阅读清单（仅自己可见，不关联项目组）",
        required=False,
    )
    groups = BoundedModelMultipleChoiceField(
        label="所属项目/课题组",
        queryset=ArchiveGroup.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, *args, group_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["groups"].queryset = group_queryset if group_queryset is not None else ArchiveGroup.objects.none()

    def clean(self):
        return _strip_cleaned_strings(super().clean())


class MaterialCategoryForm(forms.ModelForm):
    sort_order = forms.IntegerField(
        label="排序权重",
        required=False,
        min_value=0,
        max_value=MAX_DB_INT32,
        initial=0,
        help_text="数值越小越靠前显示（相同权重按名称排序）。",
    )

    class Meta:
        model = MaterialCategory
        fields = ["name", "sort_order", "description", "is_active"]
        labels = {
            "name": "分类名称",
            "sort_order": "排序权重",
            "description": "分类说明",
            "is_active": "启用",
        }

    def clean_sort_order(self):
        value = self.cleaned_data.get("sort_order")
        return 0 if value is None else value

    def clean(self):
        return _strip_cleaned_strings(super().clean())


class JournalForm(forms.ModelForm):
    CAS_PARTITION_CHOICES = (
        ("", "未标注"),
        ("1区", "1区"),
        ("1区 Top", "1区 Top"),
        ("2区", "2区"),
        ("3区", "3区"),
        ("4区", "4区"),
    )
    CCF_RANK_CHOICES = (
        ("", "未标注"),
        ("A", "CCF A"),
        ("B", "CCF B"),
        ("C", "CCF C"),
    )

    aliases = forms.CharField(
        label="别名与届次列表",
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "多个别名用逗号或换行分隔，如：TEVC, IEEE Trans. Evol. Comput."}),
    )
    cas_partition = forms.CharField(
        label="中科院分区",
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"list": "cas-partition-options", "placeholder": "如：1区、1区 Top、2区"}),
    )
    is_top = forms.BooleanField(
        label="中科院 Top 期刊",
        required=False,
    )
    ccf_rank = forms.ChoiceField(
        label="CCF 等级",
        choices=CCF_RANK_CHOICES,
        required=False,
    )
    impact_factor = forms.DecimalField(
        label="影响因子 (IF)",
        required=False,
        min_value=0,
        max_digits=7,
        decimal_places=3,
        widget=forms.NumberInput(attrs={"step": "0.001", "min": "0", "placeholder": "如：14.300"}),
    )
    issn = forms.CharField(
        label="ISSN",
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "如：1089-778X"}),
    )
    ranking_source = forms.CharField(
        label="分级来源",
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "如：手工维护 / CCF-6th & CAS-2025"}),
    )

    class Meta:
        model = Journal
        fields = [
            "name",
            "abbreviation",
            "aliases",
            "cas_partition",
            "is_top",
            "ccf_rank",
            "impact_factor",
            "issn",
            "ranking_source",
            "is_active",
        ]
        labels = {
            "name": "期刊名称",
            "abbreviation": "缩写",
            "aliases": "别名与届次列表",
            "cas_partition": "中科院分区",
            "is_top": "中科院 Top 期刊",
            "ccf_rank": "CCF 等级",
            "impact_factor": "影响因子 (IF)",
            "issn": "ISSN",
            "ranking_source": "分级来源",
            "is_active": "启用",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._parsed_is_top = False
        if self.instance and self.instance.pk:
            raw_aliases = self.instance.aliases if isinstance(self.instance.aliases, list) else []
            self.initial["aliases"] = ", ".join(str(a).strip() for a in raw_aliases if str(a).strip())

    def clean_name(self):
        name = " ".join(strip_nul(self.cleaned_data["name"]).split())
        normalized = name.casefold()
        matches = Journal.objects.filter(normalized_name=normalized)
        if self.instance.pk:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise forms.ValidationError("目录中已有相同名称的期刊，请选择现有条目或调整名称。")
        return name

    def clean_aliases(self):
        raw = self.cleaned_data.get("aliases")
        if isinstance(raw, list):
            candidates = [str(item) for item in raw]
        else:
            text = strip_nul(str(raw or "")).strip()
            if text.startswith("["):
                import json

                try:
                    parsed = json.loads(text)
                    candidates = [str(item) for item in parsed] if isinstance(parsed, list) else [text]
                except json.JSONDecodeError:
                    candidates = re.split(r"[,，;；\r\n]+", text)
            else:
                candidates = re.split(r"[,，;；\r\n]+", text)
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in candidates:
            val = " ".join(strip_nul(item).split()).strip()[:255]
            if not val:
                continue
            cf = val.casefold()
            if cf not in seen:
                seen.add(cf)
                cleaned.append(val)
        return cleaned

    def clean_cas_partition(self):
        raw = strip_nul(self.cleaned_data.get("cas_partition") or "").strip()
        try:
            canonical, parsed_is_top = parse_cas_partition_input(raw, allow_bare_top=False)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        self._parsed_is_top = parsed_is_top
        return canonical

    def clean_ccf_rank(self):
        return strip_nul(self.cleaned_data.get("ccf_rank") or "").strip().upper()

    def clean_issn(self):
        return " ".join(strip_nul(self.cleaned_data.get("issn") or "").split()).upper()

    def clean_ranking_source(self):
        return " ".join(strip_nul(self.cleaned_data.get("ranking_source") or "").split()).strip()[:120]

    def clean(self):
        cleaned = _strip_cleaned_strings(super().clean())
        cleaned["is_top"] = bool(cleaned.get("is_top") or getattr(self, "_parsed_is_top", False))
        return cleaned

    def save(self, commit=True):
        obj = super().save(commit=False)
        ranking_fields = {"cas_partition", "is_top", "ccf_rank", "impact_factor", "ranking_source"}
        if not obj.pk or (set(self.changed_data) & ranking_fields):
            if obj.cas_partition or obj.ccf_rank or obj.impact_factor is not None or obj.is_top:
                obj.ranking_updated_at = timezone.now()
                if not obj.ranking_source:
                    obj.ranking_source = "手工维护"
        if commit:
            obj.save()
        return obj


class ManagedUserCreateForm(forms.ModelForm):
    archive_groups = BoundedModelMultipleChoiceField(
        label="项目/课题组", queryset=ArchiveGroup.objects.none(), required=False, widget=forms.CheckboxSelectMultiple
    )

    class Meta:
        model = get_user_model()
        fields = ("username",)
        field_classes = {"username": UsernameField}
        labels = {"username": "用户名（必填）"}
        help_texts = {"username": "支持字母、数字及 @ . + - _（最多 150 字符）"}

    def clean_username(self):
        username = strip_nul(self.cleaned_data["username"])
        if get_user_model().objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("该用户名已存在，请使用其他用户名。")
        return username

    def clean(self):
        return _strip_cleaned_strings(super().clean())

    def __init__(self, *args, group_queryset=None, group_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["archive_groups"].queryset = (
            group_queryset if group_queryset is not None else ArchiveGroup.objects.none()
        )
        if group_choices is not None:
            self.fields["archive_groups"].choices = [
                (ModelChoiceIteratorValue(group.pk, group), str(group)) for group in group_choices
            ]

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            with transaction.atomic():
                sync_user_group_memberships(user, self.cleaned_data.get("archive_groups") or [])
        return user


class ManagedUserEditForm(forms.ModelForm):
    archive_groups = BoundedModelMultipleChoiceField(
        label="项目/课题组", queryset=ArchiveGroup.objects.none(), required=False, widget=forms.CheckboxSelectMultiple
    )

    class Meta:
        model = get_user_model()
        fields = ("username", "last_name", "first_name", "email", "is_active", "is_staff")
        labels = {
            "username": "用户名",
            "last_name": "姓",
            "first_name": "名",
            "email": "邮箱",
            "is_active": "账户启用",
            "is_staff": "管理员权限",
        }
        help_texts = {"username": "支持字母、数字及 @ . + - _"}

    def __init__(self, *args, group_queryset=None, group_choices=None, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor
        groups = group_queryset if group_queryset is not None else ArchiveGroup.objects.none()
        self.fields["archive_groups"].queryset = groups
        if group_choices is not None:
            self.fields["archive_groups"].choices = [
                (ModelChoiceIteratorValue(group.pk, group), str(group)) for group in group_choices
            ]
        if self.instance.pk:
            visible_ids = set(groups.values_list("pk", flat=True))
            gm_rows = list(GroupMembership.objects.filter(user=self.instance).values_list("group_id", "role"))
            gm_role_by_gid = {gid: role for gid, role in gm_rows}
            member_role_gids = {gid for gid, role in gm_role_by_gid.items() if role != GroupMembership.Role.MANAGER}
            manager_role_gids = {gid for gid, role in gm_role_by_gid.items() if role == GroupMembership.Role.MANAGER}
            legacy_member_gids = set(self.instance.archive_groups.values_list("pk", flat=True)) - set(
                gm_role_by_gid.keys()
            )
            legacy_manager_gids = set(
                self.instance.managed_archive_groups.filter(is_active=True).values_list("pk", flat=True)
            ) - set(gm_role_by_gid.keys())
            effective_member_gids = member_role_gids | legacy_member_gids
            effective_manager_gids = manager_role_gids | legacy_manager_gids
            self.fields["archive_groups"].initial = ArchiveGroup.objects.filter(
                pk__in=(effective_member_gids & visible_ids)
            )
            self._preserved_groups = list(ArchiveGroup.objects.filter(pk__in=(effective_member_gids - visible_ids)))
            self.managed_groups = list(
                ArchiveGroup.objects.filter(is_active=True, pk__in=effective_manager_gids).order_by("name", "pk")
            )
        else:
            self.fields["archive_groups"].initial = ArchiveGroup.objects.none()
            self._preserved_groups = []
            self.managed_groups = []
        if self.actor and not self.actor.is_superuser:
            self.fields["is_staff"].disabled = True

    def clean(self):
        cleaned = _strip_cleaned_strings(super().clean())
        if (
            self.actor
            and not self.actor.is_superuser
            and self.instance.pk
            and (self.instance.is_superuser or (self.instance.is_staff and self.instance.pk != self.actor.pk))
        ):
            raise forms.ValidationError("只有超级管理员可以修改其他管理员账户。")
        return cleaned

    def clean_username(self):
        username = strip_nul(self.cleaned_data["username"])
        matches = get_user_model().objects.filter(username__iexact=username)
        if self.instance.pk:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise forms.ValidationError("该用户名已存在，请使用其他用户名。")
        return username

    def clean_is_staff(self):
        value = self.cleaned_data.get("is_staff")
        if self.actor and not self.actor.is_superuser and not self.instance.is_staff and value:
            raise forms.ValidationError("只有超级管理员可以授予管理员权限。")
        if self.actor and self.instance.pk == self.actor.pk and self.instance.is_staff and not value:
            raise forms.ValidationError("不能取消当前登录账户的管理员权限。")
        return value

    def clean_is_active(self):
        value = self.cleaned_data.get("is_active")
        if self.actor and self.instance.pk == self.actor.pk and not value:
            raise forms.ValidationError("不能停用当前登录账户。")
        return value

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            with transaction.atomic():
                selected_groups = (
                    list(self.cleaned_data["archive_groups"]) + self._preserved_groups + self.managed_groups
                )
                sync_user_group_memberships(user, selected_groups)
        return user


class PersonalProfileForm(forms.ModelForm):
    class Meta:
        model = get_user_model()
        fields = ("last_name", "first_name", "email")
        labels = {"last_name": "姓", "first_name": "名", "email": "邮箱"}
        widgets = {
            "last_name": forms.TextInput(attrs={"autocomplete": "family-name"}),
            "first_name": forms.TextInput(attrs={"autocomplete": "given-name"}),
            "email": forms.EmailInput(
                attrs={
                    "autocomplete": "email",
                    "autocorrect": "off",
                    "autocapitalize": "none",
                    "spellcheck": "false",
                }
            ),
        }

    def clean(self):
        return _strip_cleaned_strings(super().clean())


class ArchiveGroupForm(forms.ModelForm):
    class Meta:
        model = ArchiveGroup
        fields = ["name", "description", "default_lifecycle_status", "members", "managers", "is_active"]
        labels = {
            "name": "分组名称",
            "description": "分组说明",
            "default_lifecycle_status": "上传默认生命周期状态",
            "members": "成员",
            "managers": "项目负责人/集合管理员",
            "is_active": "启用",
        }
        widgets = {"members": forms.CheckboxSelectMultiple, "managers": forms.CheckboxSelectMultiple}
        field_classes = {"members": BoundedModelMultipleChoiceField, "managers": BoundedModelMultipleChoiceField}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "default_lifecycle_status" in self.fields:
            self.fields["default_lifecycle_status"].required = False
            self.fields["default_lifecycle_status"].choices = [
                ("", "未指定（上传默认为草稿）"),
                *MaterialLifecycleStatus.choices,
            ]
        if self.instance.pk and self.instance.is_public:
            for field_name in ("members", "managers", "is_active"):
                self.fields.pop(field_name, None)
            return
        user_model = get_user_model()
        base_q = Q(is_active=True, is_superuser=False)
        if self.instance.pk:
            gm_rows = list(GroupMembership.objects.filter(group=self.instance).values_list("user_id", "role"))
            gm_member_ids = [uid for uid, role in gm_rows if role != GroupMembership.Role.MANAGER]
            gm_manager_ids = [uid for uid, role in gm_rows if role == GroupMembership.Role.MANAGER]
            existing_member_ids = list(set(self.instance.members.values_list("pk", flat=True)) | set(gm_member_ids))
            existing_manager_ids = list(set(self.instance.managers.values_list("pk", flat=True)) | set(gm_manager_ids))
            self.fields["members"].queryset = (
                user_model.objects.filter(base_q | Q(pk__in=existing_member_ids)).distinct().order_by("username", "pk")
            )
            self.fields["managers"].queryset = (
                user_model.objects.filter(base_q | Q(pk__in=existing_manager_ids)).distinct().order_by("username", "pk")
            )
        else:
            candidate_qs = user_model.objects.filter(base_q).order_by("username", "pk")
            self.fields["members"].queryset = candidate_qs
            self.fields["managers"].queryset = candidate_qs

    def clean(self):
        cleaned = _strip_cleaned_strings(super().clean())
        if self.instance.pk and not self.instance.is_public and self.instance.is_active:
            will_be_active = cleaned.get("is_active", True)
            if will_be_active and "managers" in cleaned:
                non_mgr_gm_uids = (
                    GroupMembership.objects.filter(group=self.instance)
                    .exclude(role=GroupMembership.Role.MANAGER)
                    .values("user_id")
                )
                had_active_managers = (
                    GroupMembership.objects.filter(
                        group=self.instance,
                        role=GroupMembership.Role.MANAGER,
                        user__is_active=True,
                    ).exists()
                    or self.instance.managers.filter(is_active=True).exclude(pk__in=non_mgr_gm_uids).exists()
                )
                had_any_managers = (
                    had_active_managers
                    or GroupMembership.objects.filter(
                        group=self.instance,
                        role=GroupMembership.Role.MANAGER,
                    ).exists()
                    or self.instance.managers.exclude(pk__in=non_mgr_gm_uids).exists()
                )
                selected_managers = list(cleaned.get("managers") or [])
                if had_active_managers and not any(u.is_active for u in selected_managers):
                    self.add_error("managers", "项目组至少需要保留一名有效负责人，无法移除最后一位负责人。")
                elif had_any_managers and not selected_managers:
                    self.add_error("managers", "项目组至少需要保留一名负责人，无法移除最后一位负责人。")
        return cleaned


def parse_allowed_cidrs(raw_value) -> list[str]:
    if raw_value is None:
        return []
    if isinstance(raw_value, (list, tuple)):
        candidates = [strip_nul(str(item)).strip() for item in raw_value]
    else:
        text = strip_nul(str(raw_value)).strip()
        candidates = [part.strip() for part in re.split(r"[\s,;]+", text) if part.strip()]
    normalized: list[str] = []
    seen: set[str] = set()
    for entry in candidates:
        if not entry:
            continue
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError as exc:
            raise forms.ValidationError(f"无效的 IP 或 CIDR 网段：{entry}") from exc
        cidr_str = str(net)
        if cidr_str not in seen:
            seen.add(cidr_str)
            normalized.append(cidr_str)
    return normalized


class PersonalAccessTokenCreateForm(forms.Form):
    name = forms.CharField(
        label="令牌名称",
        max_length=100,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "placeholder": "例如：Claude Code / 实验室 CLI",
            }
        ),
    )
    scopes = forms.MultipleChoiceField(
        label="权限范围",
        choices=[
            ("read", "只读（read）：检索、浏览、下载与导出引用"),
            ("write", "写入（write）：上传、替换版本、编辑元数据与整理"),
            ("delete", "删除（delete）：移入回收站与恢复（不提供永久清理）"),
        ],
        initial=["read"],
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": "请至少选择一个权限范围。"},
    )
    allowed_groups = BoundedModelMultipleChoiceField(
        label="授权项目组（可选）",
        queryset=ArchiveGroup.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="留空表示继承账号全部已授权分组；勾选后该令牌仅可访问所选分组。",
    )
    expires_in_days = forms.IntegerField(
        label="有效期（天，可选）",
        required=False,
        min_value=1,
        max_value=3650,
        help_text="留空表示按系统策略上限自动设置；建议为 Agent 令牌设置 30–90 天。",
        widget=forms.NumberInput(attrs={"min": 1, "max": 3650, "placeholder": "例如：90"}),
    )
    allowed_cidrs = forms.CharField(
        label="IP / CIDR 白名单（可选）",
        required=False,
        help_text="每行或逗号分隔一个 IP/CIDR（如 10.20.0.0/16 或 192.168.1.10）；留空表示不限制来源 IP。",
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "例如：10.20.0.0/16, 192.168.1.10（留空不限制）",
                "spellcheck": "false",
                "autocorrect": "off",
                "autocapitalize": "none",
            }
        ),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if user is not None:
            self.fields["allowed_groups"].queryset = accessible_groups(user).order_by("name", "pk")
        max_ttl = max(0, int(getattr(settings, "MAX_PAT_TTL_DAYS", 365)))
        if max_ttl > 0:
            self.fields["expires_in_days"].widget.attrs["max"] = max_ttl
            self.fields[
                "expires_in_days"
            ].help_text = f"最长 {max_ttl} 天；留空将默认设为 {max_ttl} 天。建议为 Agent 令牌设置 30–90 天。"
        else:
            self.fields["expires_in_days"].help_text = "留空表示长期有效；建议为 Agent 令牌设置 30–90 天。"

    def clean_name(self):
        name = strip_nul(self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("令牌名称不能为空。")
        return name

    def clean_expires_in_days(self):
        val = self.cleaned_data.get("expires_in_days")
        max_ttl = max(0, int(getattr(settings, "MAX_PAT_TTL_DAYS", 365)))
        if val is not None and max_ttl > 0 and val > max_ttl:
            raise forms.ValidationError(f"令牌有效期不能超过系统上限 {max_ttl} 天。")
        return val

    def clean_allowed_cidrs(self):
        return parse_allowed_cidrs(self.cleaned_data.get("allowed_cidrs") or "")

    def clean(self):
        cleaned = _strip_cleaned_strings(super().clean())
        if self.user is not None and getattr(self.user, "pk", None):
            limit = max(1, int(getattr(settings, "MAX_ACTIVE_PATS_PER_USER", 50)))
            now = timezone.now()
            active_count = (
                PersonalAccessToken.objects.filter(user=self.user, revoked_at__isnull=True)
                .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
                .count()
            )
            if active_count >= limit:
                raise forms.ValidationError(f"单个用户最多同时保有 {limit} 个有效访问令牌，请先吊销不再使用的旧令牌。")
        return cleaned


class TeamInfoPasswordChangeForm(PasswordChangeForm):
    revoke_existing_tokens = forms.BooleanField(
        label="同时吊销所有现有 Agent 访问令牌（推荐）",
        required=False,
        initial=True,
        help_text="修改密码后立即吊销名下所有有效 PAT；如确认当前客户端可信且需继续使用，可取消勾选。",
    )


class GroupMembershipAddForm(forms.Form):
    user = BoundedModelChoiceField(
        label="选择用户",
        queryset=None,
    )
    role = forms.ChoiceField(
        label="分配角色",
        choices=GroupMembership.Role.choices,
        initial=GroupMembership.Role.CONTRIBUTOR,
    )

    def __init__(self, *args, user_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        user_model = get_user_model()
        self.fields["user"].queryset = (
            user_queryset
            if user_queryset is not None
            else user_model.objects.filter(is_active=True, is_superuser=False).order_by("username", "pk")
        )


class GroupOwnershipTransferForm(forms.Form):
    from_user = BoundedModelChoiceField(label="原上传者（转出）", queryset=None)
    to_user = BoundedModelChoiceField(label="目标接收人（转入）", queryset=None)

    def __init__(self, *args, from_queryset=None, to_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        user_model = get_user_model()
        empty = user_model.objects.none()
        self.fields["from_user"].queryset = from_queryset if from_queryset is not None else empty
        self.fields["to_user"].queryset = to_queryset if to_queryset is not None else empty

    def clean(self):
        cleaned = _strip_cleaned_strings(super().clean())
        from_user = cleaned.get("from_user")
        to_user = cleaned.get("to_user")
        if from_user and to_user and from_user.pk == to_user.pk:
            raise forms.ValidationError("原上传者与目标接收人不能为同一账号。")
        return cleaned


def _template_nodes_to_lines(nodes, prefix="") -> list[str]:
    lines = []
    if not isinstance(nodes, list):
        return lines
    for node in nodes:
        if isinstance(node, str):
            clean_node, is_req = _parse_template_node_name(node)
            if not clean_node:
                continue
            path = f"{prefix}/{clean_node}" if prefix else clean_node
            lines.append(f"*{path}" if is_req else path)
        elif isinstance(node, dict):
            raw_name = str(node.get("name") or "").strip()
            name, name_req = _parse_template_node_name(raw_name)
            if not name:
                continue
            is_req = bool(node.get("required")) or name_req
            path = f"{prefix}/{name}" if prefix else name
            children = node.get("children") or []
            if children:
                if is_req:
                    lines.append(f"*{path}")
                lines.extend(_template_nodes_to_lines(children, prefix=path))
            else:
                lines.append(f"*{path}" if is_req else path)
    return lines


def _lines_to_template_nodes(text: str) -> list[dict]:
    import json

    stripped = strip_nul(text or "").strip()
    if not stripped:
        raise forms.ValidationError("请至少填写一条目录路径或有效的模板 JSON 结构。")
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise forms.ValidationError(f"模板 JSON 格式错误：{exc.msg}") from exc
        if not isinstance(parsed, list) or not parsed:
            raise forms.ValidationError("模板 JSON 必须是非空数组。")
        return parsed

    root_nodes: list[dict] = []
    root_index: dict[str, dict] = {}
    for raw_line in stripped.splitlines():
        raw_trimmed = raw_line.strip().strip("/")
        if not raw_trimmed:
            continue
        line_body, line_required = _parse_template_node_name(raw_trimmed)
        line_body = line_body.strip("/")
        segments = [seg.strip() for seg in line_body.split("/") if seg.strip()]
        if not segments:
            continue
        curr_list = root_nodes
        curr_map = root_index
        for idx, raw_seg in enumerate(segments):
            seg_name, seg_required = _parse_template_node_name(raw_seg)
            if not seg_name:
                raise forms.ValidationError("目录名称不能为空。")
            is_req = seg_required or (line_required and idx == len(segments) - 1)
            if seg_name not in curr_map:
                node: dict = {"name": seg_name, "children": []}
                if is_req:
                    node["required"] = True
                curr_list.append(node)
                curr_map[seg_name] = node
            elif is_req:
                curr_map[seg_name]["required"] = True
            parent_node = curr_map[seg_name]
            curr_list = parent_node["children"]
            curr_map = {child["name"]: child for child in curr_list if isinstance(child, dict) and "name" in child}
    if not root_nodes:
        raise forms.ValidationError("请至少填写一条有效目录路径。")
    return root_nodes


class FolderTemplateForm(forms.ModelForm):
    paths_text = forms.CharField(
        label="目录结构（每行一条路径，用 / 分隔多级目录，或粘贴 JSON 数组）",
        widget=forms.Textarea(
            attrs={
                "rows": 6,
                "placeholder": "*01_立项材料\n02_实验数据/原始记录 [必交]\n02_实验数据/处理脚本\n03_结题归档",
            }
        ),
        help_text='支持每行一条相对路径（如 01_文献/原始PDF），在行首加 * 或行尾加 [必交] 可标记为必交交付目录；也支持直接粘贴含 "required": true 的 JSON 数组。',
    )

    class Meta:
        model = FolderTemplate
        fields = ["name", "description", "group", "is_active"]
        labels = {
            "name": "模板名称",
            "description": "模板说明",
            "group": "适用项目/课题组（留空表示全局可用）",
            "is_active": "启用",
        }

    def __init__(self, *args, group_queryset=None, allow_global=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.allow_global = bool(allow_global)
        qs = group_queryset if group_queryset is not None else ArchiveGroup.objects.none()
        self.fields["group"].queryset = qs
        self.fields["group"].required = not allow_global
        if not allow_global:
            self.fields["group"].label = "适用项目/课题组"
            self.fields["group"].empty_label = None
        if self.instance.pk and "paths_text" not in self.data:
            self.fields["paths_text"].initial = "\n".join(_template_nodes_to_lines(self.instance.structure_json))

    def clean_name(self):
        name = " ".join(strip_nul(self.cleaned_data.get("name") or "").split())
        if not name:
            raise forms.ValidationError("模板名称不能为空。")
        return name

    def clean_group(self):
        group = self.cleaned_data.get("group")
        if not self.allow_global and group is None:
            raise forms.ValidationError("请选择有管理权限的项目/课题组。")
        return group

    def clean_paths_text(self):
        raw = self.cleaned_data.get("paths_text") or ""
        nodes = _lines_to_template_nodes(raw)
        try:
            _parse_template_nodes(nodes, base_depth=0, base_rel="")
        except Exception as exc:
            msg = getattr(exc, "message", None) or (exc.messages[0] if getattr(exc, "messages", None) else str(exc))
            raise forms.ValidationError(msg) from exc
        self._parsed_structure = nodes
        return raw

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.structure_json = getattr(self, "_parsed_structure", [])
        if commit:
            obj.save()
        return obj


class TagRenameMergeForm(forms.Form):
    source_tag_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    target_name = forms.CharField(
        label="重命名 / 合并至目标标签",
        max_length=80,
        widget=forms.TextInput(attrs={"placeholder": "输入新标签名称或已有标签名"}),
    )

    def clean_target_name(self):
        name = strip_nul(self.cleaned_data.get("target_name") or "").strip().lstrip("#")
        if not name:
            raise forms.ValidationError("目标标签名称不能为空。")
        return name
