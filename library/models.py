import hashlib
import hmac
import re
import secrets
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Greatest, Least, Lower
from django.utils import timezone
from django.utils.text import slugify


def original_upload_path(instance, filename):
    return f"originals/{instance.material_id}/{instance.version_number}/{uuid.uuid4().hex}"


def preview_upload_path(instance, filename):
    return f"previews/{instance.material_id}/{instance.version_number}/{uuid.uuid4().hex}.pdf"


def stored_file_path(instance, filename):
    return f"objects/{instance.sha256[:2]}/{instance.sha256}"


class MaterialLifecycleStatus(models.TextChoices):
    DRAFT = "draft", "草稿"
    IN_REVIEW = "in_review", "待审阅"
    APPROVED = "approved", "已审定"
    FINAL = "final", "定稿"
    ARCHIVED = "archived", "已归档"


class ArchiveGroup(models.Model):
    class Sensitivity(models.TextChoices):
        NORMAL = "normal", "普通"
        INTERNAL = "internal", "内部"
        CONFIDENTIAL = "confidential", "机密"
        SECRET = "secret", "绝密"

    name = models.CharField(max_length=120, unique=True)
    description = models.CharField(max_length=500, blank=True)
    members = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="archive_groups")
    managers = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="managed_archive_groups")
    is_public = models.BooleanField(default=False)
    allow_public_write = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    sensitivity = models.CharField(
        max_length=16,
        choices=Sensitivity.choices,
        default=Sensitivity.NORMAL,
    )
    allow_external_share = models.BooleanField(default=True)
    default_lifecycle_status = models.CharField(
        max_length=24,
        choices=MaterialLifecycleStatus.choices,
        blank=True,
        default="",
    )
    publication_author_rules = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="课题组默认作者匹配规则",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class GroupMembership(models.Model):
    class Role(models.TextChoices):
        VIEWER = "viewer", "只读查看者"
        CONTRIBUTOR = "contributor", "协作成员"
        EDITOR = "editor", "内容编辑者"
        MANAGER = "manager", "项目组负责人"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="group_memberships",
    )
    group = models.ForeignKey(
        ArchiveGroup,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.CONTRIBUTOR,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["group_id", "user_id"]
        indexes = [
            models.Index(fields=["group", "role"], name="gm_group_role_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["user", "group"], name="unique_user_group_membership"),
        ]

    def __str__(self):
        return f"GroupMembership(user={self.user_id}, group={self.group_id}, role={self.role})"


class MaterialCategory(models.Model):
    name = models.CharField(max_length=120, unique=True)
    sort_order = models.PositiveIntegerField(default=0)
    description = models.CharField(max_length=300, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name_plural = "资料分类"

    def __str__(self):
        return self.name


class Journal(models.Model):
    name = models.CharField(max_length=255)
    normalized_name = models.CharField(max_length=255, unique=True)
    abbreviation = models.CharField(max_length=80, blank=True)
    aliases = models.JSONField(default=list, blank=True, verbose_name="别名与届次列表")
    cas_partition = models.CharField(max_length=32, blank=True, default="")
    is_top = models.BooleanField(default=False, db_index=True, verbose_name="中科院 Top 期刊")
    ccf_rank = models.CharField(max_length=16, blank=True, default="")
    impact_factor = models.DecimalField(max_digits=7, decimal_places=3, null=True, blank=True)
    issn = models.CharField(max_length=32, blank=True, default="")
    ranking_source = models.CharField(max_length=120, blank=True, default="", verbose_name="分级来源")
    ranking_updated_at = models.DateTimeField(null=True, blank=True, verbose_name="分级更新时间")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.normalized_name = " ".join(self.name.split()).casefold()
        super().save(*args, **kwargs)


class MaterialCollection(models.Model):
    name = models.CharField(max_length=160)
    description = models.CharField(max_length=500, blank=True)
    groups = models.ManyToManyField(ArchiveGroup, blank=True, related_name="collections")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_collections"
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class UploadBatch(models.Model):
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="upload_batches")
    created_at = models.DateTimeField(auto_now_add=True)
    title = models.CharField(max_length=160, blank=True)

    class Meta:
        ordering = ["-created_at"]


class StoredFile(models.Model):
    sha256 = models.CharField(max_length=64, unique=True)
    file = models.FileField(upload_to=stored_file_path)
    file_size = models.PositiveBigIntegerField(default=0)
    content_type = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.sha256


class Folder(models.Model):
    group = models.ForeignKey(ArchiveGroup, on_delete=models.PROTECT, related_name="folders")
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")
    template = models.ForeignKey(
        "FolderTemplate",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="applied_folders",
    )
    name = models.CharField(max_length=160)
    normalized_name = models.CharField(max_length=160)
    description = models.CharField(max_length=500, blank=True)
    is_locked = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deletion_batch = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]
        indexes = [
            models.Index(fields=["group", "deleted_at", "parent", "name"], name="folder_grp_del_par_name_idx"),
            models.Index(fields=["deleted_at", "deletion_batch"], name="folder_del_batch_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["group", "parent", "normalized_name"],
                condition=models.Q(deleted_at__isnull=True, parent__isnull=False),
                name="unique_active_child_folder",
            ),
            models.UniqueConstraint(
                fields=["group", "normalized_name"],
                condition=models.Q(deleted_at__isnull=True, parent__isnull=True),
                name="unique_active_root_folder",
            ),
            models.CheckConstraint(
                condition=models.Q(parent__isnull=True) | ~models.Q(parent=models.F("pk")),
                name="folder_no_self_parent",
            ),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.normalized_name = self.name.strip().casefold()
        is_new = self._state.adding
        update_fields = kwargs.get("update_fields")
        self._needs_search_reindex = (not is_new) and (
            update_fields is None
            or any(field in update_fields for field in ("name", "parent", "parent_id", "group", "group_id"))
        )
        super().save(*args, **kwargs)


def normalize_tag_name(raw_name: str) -> str:
    return " ".join((raw_name or "").replace("\x00", "").split()).strip()


def build_unique_tag_slug(name: str, *, exclude_pk: int | None = None) -> str:
    base = slugify(name, allow_unicode=True)[:80]
    if not base:
        base = f"tag-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:12]}"
    candidate = base[:96]
    qs = Tag.objects.all()
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    if not qs.filter(slug=candidate).exists():
        return candidate
    suffix = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    candidate = f"{base[:87]}-{suffix}"
    counter = 2
    while qs.filter(slug=candidate).exists():
        tag_sfx = f"-{suffix}-{counter}"
        candidate = f"{base[: 96 - len(tag_sfx)]}{tag_sfx}"
        counter += 1
    return candidate


class Tag(models.Model):
    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(max_length=96, unique=True, allow_unicode=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(Lower("name"), name="uniq_tag_name_ci"),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name = normalize_tag_name(self.name)[:80]
        if not self.slug:
            self.slug = build_unique_tag_slug(self.name, exclude_pk=self.pk)
        super().save(*args, **kwargs)

    @classmethod
    def get_or_create_normalized(cls, raw_name: str) -> "Tag | None":
        cleaned = normalize_tag_name(raw_name)[:80]
        if not cleaned:
            return None
        existing = cls.objects.filter(name__iexact=cleaned).order_by("pk").first()
        if existing is not None:
            return existing
        try:
            with transaction.atomic():
                return cls.objects.create(name=cleaned, slug=build_unique_tag_slug(cleaned))
        except IntegrityError:
            return (
                cls.objects.filter(name__iexact=cleaned).order_by("pk").first()
                or cls.objects.annotate(_name_lower=Lower("name"))
                .filter(_name_lower=cleaned.lower())
                .order_by("pk")
                .first()
                or cls.objects.get(name=cleaned)
            )


class FolderTemplate(models.Model):
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=500, blank=True, default="")
    group = models.ForeignKey(
        ArchiveGroup,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="folder_templates",
    )
    structure_json = models.JSONField(default=list)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_folder_templates",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["group", "name"],
                condition=models.Q(group__isnull=False),
                name="unique_group_folder_template_name",
            ),
            models.UniqueConstraint(
                fields=["name"],
                condition=models.Q(group__isnull=True),
                name="unique_global_folder_template_name",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValidationError({"name": "目录模板名称不能为空。"})
        if not isinstance(self.structure_json, list):
            raise ValidationError({"structure_json": "模板结构必须是目录列表。"})


class CollectionItem(models.Model):
    collection = models.ForeignKey(MaterialCollection, on_delete=models.CASCADE, related_name="items")
    material = models.ForeignKey("Material", on_delete=models.CASCADE, related_name="collection_items")
    position = models.PositiveIntegerField(default=0)
    curator_note = models.CharField(max_length=1000, blank=True, default="")
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="added_collection_items",
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "added_at", "pk"]
        indexes = [
            models.Index(fields=["collection", "position"], name="colitem_col_pos_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["collection", "material"], name="unique_collection_material_item"),
        ]

    def __str__(self):
        return f"CollectionItem(col={self.collection_id}, mat={self.material_id})"


def sync_material_tag_items(material) -> list[Tag]:
    if material is None or not getattr(material, "pk", None):
        return []
    raw_parts = [part.strip() for part in re.split(r"[,，]+", str(material.tags or "")) if part.strip()]
    seen: set[str] = set()
    tags_to_set: list[Tag] = []
    for raw in raw_parts:
        cleaned = normalize_tag_name(raw)[:80]
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        tag_obj = Tag.get_or_create_normalized(cleaned)
        if tag_obj is not None:
            tags_to_set.append(tag_obj)
    material.tag_items.set(tags_to_set)
    return tags_to_set


def sync_material_tags_from_items(material, *, max_length: int = 500) -> str:
    if material is None or not getattr(material, "pk", None):
        return ""
    names: list[str] = []
    seen: set[str] = set()
    for tag in material.tag_items.order_by("pk"):
        key = tag.name.casefold()
        if key not in seen:
            seen.add(key)
            names.append(tag.name)
    joined = ", ".join(names)
    if len(joined) > max_length:
        raise ValidationError({"tags": f"标签总长度不能超过 {max_length} 个字符。"})
    if material.tags != joined:
        material.tags = joined
        material._skip_tag_sync = True
        try:
            material.save(update_fields=["tags", "updated_at"])
        finally:
            material._skip_tag_sync = False
    return joined


class Material(models.Model):
    class RecordType(models.TextChoices):
        MATERIAL = "material", "一般资料"
        PUBLICATION = "publication", "已发表成果"
        PATENT = "patent", "专利与软著"
        PROJECT = "project", "科研项目"
        THESIS = "thesis", "学位论文"
        CODE_DATA = "code_data", "代码与数据"
        TEACHING = "teaching", "教学材料"

    LifecycleStatus = MaterialLifecycleStatus
    delivery_required = models.JSONField(default=list, blank=True)

    title = models.CharField(max_length=255)
    folder = models.ForeignKey(Folder, null=True, blank=True, on_delete=models.PROTECT, related_name="materials")
    folder_deletion_batch = models.UUIDField(null=True, blank=True)
    description = models.TextField(blank=True)
    category = models.ForeignKey(
        MaterialCategory, null=True, blank=True, on_delete=models.SET_NULL, related_name="materials"
    )
    tags = models.CharField(max_length=500, blank=True, help_text="多个标签用逗号分隔")
    tag_items = models.ManyToManyField(Tag, blank=True, related_name="materials")
    groups = models.ManyToManyField(ArchiveGroup, related_name="materials")
    collections = models.ManyToManyField(
        MaterialCollection,
        through="CollectionItem",
        blank=True,
        related_name="materials",
    )
    upload_batch = models.ForeignKey(
        UploadBatch, null=True, blank=True, on_delete=models.SET_NULL, related_name="materials"
    )
    record_type = models.CharField(max_length=20, choices=RecordType.choices, default=RecordType.MATERIAL)
    lifecycle_status = models.CharField(
        max_length=20,
        choices=LifecycleStatus.choices,
        default=LifecycleStatus.APPROVED,
        db_index=True,
    )
    is_locked = models.BooleanField(default=False)
    document_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    due_note = models.CharField(max_length=255, blank=True, default="")
    assigned_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_review_materials",
    )
    extra_metadata = models.JSONField(default=dict, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="uploaded_materials"
    )
    current_version = models.ForeignKey(
        "MaterialVersion", null=True, blank=True, on_delete=models.PROTECT, related_name="current_for"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deleted_materials",
    )

    class Meta:
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["deleted_at", "updated_at"]),
            models.Index(fields=["deleted_at", "created_at"], name="mat_del_created_idx"),
            models.Index(fields=["deleted_at", "folder", "updated_at"], name="mat_del_folder_upd_idx"),
            models.Index(fields=["deleted_at", "record_type", "document_date"], name="mat_del_type_docdate_idx"),
            models.Index(fields=["deleted_at", "category"], name="mat_del_cat_idx"),
            models.Index(fields=["deleted_at", "uploaded_by"], name="mat_del_uploader_idx"),
            models.Index(fields=["deleted_at", "lifecycle_status"], name="mat_del_lifecycle_idx"),
            models.Index(fields=["due_date"], name="mat_due_date_idx"),
            models.Index(fields=["assigned_reviewer"], name="mat_reviewer_idx"),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        is_new = self._state.adding
        update_fields = kwargs.get("update_fields")
        skip_tag_sync = getattr(self, "_skip_tag_sync", False)
        super().save(*args, **kwargs)
        if skip_tag_sync:
            return
        if is_new:
            should_sync = bool((self.tags or "").strip())
        elif update_fields is not None:
            should_sync = "tags" in update_fields
        else:
            should_sync = "tags" not in self.get_deferred_fields()
        if should_sync:
            sync_material_tag_items(self)

    @property
    def is_deleted(self):
        return self.deleted_at is not None

    @property
    def original_name(self):
        if self.current_version_id:
            return self.current_version.original_name
        return ""

    @property
    def extension(self):
        return self.current_version.extension if self.current_version_id else ""

    @property
    def processing_status(self):
        return self.current_version.status if self.current_version_id else "pending"


class MaterialVersion(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "排队中"
        PROCESSING = "processing", "处理中"
        READY = "ready", "已完成"
        FAILED = "failed", "解析失败"

    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="versions")
    version_number = models.PositiveIntegerField()
    original_file = models.FileField(upload_to=original_upload_path)
    stored_file = models.ForeignKey(
        StoredFile, null=True, blank=True, on_delete=models.PROTECT, related_name="versions"
    )
    preview_file = models.FileField(upload_to=preview_upload_path, blank=True)
    original_name = models.CharField(max_length=255)
    extension = models.CharField(max_length=20, blank=True)
    content_type = models.CharField(max_length=160, blank=True)
    file_size = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    extracted_text = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    error_message = models.CharField(max_length=500, blank=True)
    change_note = models.CharField(max_length=300, blank=True, default="")
    version_label = models.CharField(max_length=64, blank=True, default="")
    suggested_metadata = models.JSONField(default=dict, blank=True)
    extraction_meta = models.JSONField(default=dict, blank=True)
    security_flags = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-version_number"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="mv_status_created_idx"),
            models.Index(fields=["status", "updated_at"], name="mv_status_updated_idx"),
            models.Index(fields=["extension"], name="mv_extension_idx"),
            models.Index(fields=["sha256"], name="mv_sha256_idx"),
        ]
        constraints = [models.UniqueConstraint(fields=["material", "version_number"], name="unique_material_version")]

    _loaded_extracted_text_hash: str | None = None

    def __str__(self):
        return f"{self.material.title} v{self.version_number}"

    def save(self, *args, **kwargs):
        is_new = self._state.adding
        update_fields = kwargs.get("update_fields")
        skip_sync = getattr(self, "_skip_text_chunk_sync", False)
        loaded_hash = getattr(self, "_loaded_extracted_text_hash", None)
        text_deferred = "extracted_text" in self.get_deferred_fields()

        super().save(*args, **kwargs)

        current_hash = None if text_deferred else self._hash_extracted_text(self.extracted_text)
        if not text_deferred and (is_new or update_fields is None or "extracted_text" in update_fields):
            self._loaded_extracted_text_hash = current_hash

        if skip_sync:
            return
        if is_new:
            should_sync = (not text_deferred) and bool((self.extracted_text or "").strip())
        elif text_deferred:
            should_sync = False
        elif loaded_hash is not None and current_hash == loaded_hash:
            should_sync = False
        elif update_fields is not None:
            should_sync = "extracted_text" in update_fields
        else:
            should_sync = True
        if should_sync:
            from .services.search import sync_version_text_chunks

            sync_version_text_chunks(self)

    @staticmethod
    def _hash_extracted_text(value: str | None) -> str:
        return hashlib.sha256((value or "").encode("utf-8")).hexdigest()

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "extracted_text" in field_names:
            idx = field_names.index("extracted_text")
            raw_text = values[idx]
            instance._loaded_extracted_text_hash = (
                cls._hash_extracted_text(raw_text) if raw_text is not models.DEFERRED else None
            )
        else:
            instance._loaded_extracted_text_hash = None
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        if "extracted_text" not in self.get_deferred_fields() and (fields is None or "extracted_text" in fields):
            self._loaded_extracted_text_hash = self._hash_extracted_text(self.extracted_text)


class MaterialTextChunk(models.Model):
    version = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE, related_name="text_chunks")
    seq = models.PositiveIntegerField()
    page_number = models.PositiveIntegerField(null=True, blank=True)
    char_start = models.PositiveIntegerField(null=True, blank=True)
    char_end = models.PositiveIntegerField(null=True, blank=True)
    content = models.TextField()
    search_tokens = models.TextField(blank=True)

    class Meta:
        ordering = ["version_id", "seq"]
        indexes = [
            models.Index(fields=["version", "page_number"], name="mtc_ver_page_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["version", "seq"], name="uniq_material_text_chunk_version_seq"),
        ]

    def __str__(self):
        return f"TextChunk({self.version_id}#{self.seq})"


class UploadBatchItem(models.Model):
    batch = models.ForeignKey(UploadBatch, on_delete=models.CASCADE, related_name="items")
    material = models.OneToOneField(
        Material, null=True, blank=True, on_delete=models.SET_NULL, related_name="batch_item"
    )
    original_name = models.CharField(max_length=255)
    status = models.CharField(
        max_length=20, choices=MaterialVersion.Status.choices, default=MaterialVersion.Status.PENDING
    )
    error_message = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["batch", "status"], name="ubi_batch_status_idx"),
        ]


class PublicationMetadata(models.Model):
    class AuthorRole(models.TextChoices):
        FIRST = "first", "第一作者"
        CORRESPONDING = "corresponding", "通讯作者"
        FIRST_CORRESPONDING = "first_corresponding", "第一/通讯作者"
        CO_FIRST = "co_first", "共同第一作者"

    material = models.OneToOneField(Material, on_delete=models.CASCADE, related_name="publication")
    entry_type = models.CharField(max_length=64, blank=True, default="")
    citation_key = models.CharField(max_length=120, blank=True, default="")
    bibtex_raw = models.TextField(blank=True)
    authors = models.TextField(blank=True)
    authors_search = models.TextField(blank=True, default="")
    author_role = models.CharField(
        max_length=32,
        choices=AuthorRole.choices,
        blank=True,
        default="",
        db_index=True,
    )
    corresponding_authors = models.CharField(max_length=500, blank=True, default="")
    publication_date = models.DateField(null=True, blank=True)
    publication_year = models.PositiveSmallIntegerField(null=True, blank=True)
    publication_month = models.PositiveSmallIntegerField(null=True, blank=True)
    journal = models.ForeignKey(Journal, null=True, blank=True, on_delete=models.SET_NULL, related_name="publications")
    journal_name = models.CharField(max_length=255, blank=True)
    booktitle = models.CharField(max_length=255, blank=True, default="")
    publisher = models.CharField(max_length=255, blank=True, default="")
    volume = models.CharField(max_length=80, blank=True)
    issue = models.CharField(max_length=80, blank=True)
    pages = models.CharField(max_length=120, blank=True)
    doi = models.CharField(max_length=255, blank=True)
    url = models.URLField(max_length=500, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["publication_year", "publication_date"], name="pub_year_date_idx"),
            models.Index(fields=["publication_date"], name="pub_date_idx"),
            models.Index(fields=["doi"], name="pub_doi_idx"),
        ]

    def save(self, *args, **kwargs):
        from .services.bibliography import build_authors_search_text

        update_fields = kwargs.get("update_fields")
        if update_fields is None:
            self.authors_search = build_authors_search_text(self.authors)
        else:
            fields_set = set(update_fields)
            if "authors" in fields_set:
                self.authors_search = build_authors_search_text(self.authors)
                fields_set.add("authors_search")
                kwargs["update_fields"] = list(fields_set)
        super().save(*args, **kwargs)

    @property
    def displayed_journal(self):
        return self.journal_name or (self.journal.name if self.journal_id else "")

    @property
    def journal_abbreviation(self):
        if self.journal_id and self.journal:
            return (self.journal.abbreviation or "").strip()
        return ""

    @property
    def displayed_journal_with_abbr(self):
        name = self.displayed_journal
        abbr = self.journal_abbreviation
        if name and abbr and abbr.casefold() not in name.casefold():
            return f"{name} ({abbr})"
        return name or abbr

    @property
    def author_role_label(self):
        return self.get_author_role_display() if self.author_role else ""

    @property
    def author_role_badges(self):
        from .services.bibliography import author_role_badges

        return author_role_badges(self.author_role)

    @property
    def author_role_search_text(self):
        from .services.bibliography import author_role_search_text

        return author_role_search_text(self.author_role)


class UserAccountState(models.Model):
    class SecurityRole(models.TextChoices):
        STANDARD = "standard", "标准用户"
        OPS_ADMIN = "ops_admin", "系统运维员"
        AUDITOR = "auditor", "安全审计员"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="account_state")
    must_change_password = models.BooleanField(default=True)
    start_on_workbench = models.BooleanField(default=False)
    onboarding_dismissed = models.BooleanField(default=False)
    security_role = models.CharField(
        max_length=16,
        choices=SecurityRole.choices,
        default=SecurityRole.STANDARD,
    )


class AuditLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_events"
    )
    action = models.CharField(max_length=80)
    object_type = models.CharField(max_length=80, blank=True)
    object_id = models.CharField(max_length=80, blank=True)
    source = models.CharField(max_length=24, blank=True, default="", db_index=True)
    token_prefix = models.CharField(max_length=24, blank=True, default="", db_index=True)
    remote_ip = models.CharField(max_length=64, blank=True, default="", db_index=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["action", "-created_at"], name="audit_action_created_idx"),
            models.Index(fields=["actor", "-created_at"], name="audit_actor_created_idx"),
            models.Index(fields=["object_type", "object_id", "-created_at"], name="audit_obj_created_idx"),
        ]

    def save(self, *args, **kwargs):
        if isinstance(self.details, dict):
            update_fields = kwargs.get("update_fields")
            update_fields_set = set(update_fields) if update_fields is not None else None
            if not self.source:
                raw_source = self.details.get("source")
                if raw_source:
                    self.source = str(raw_source).replace("\x00", "").strip()[:24]
                    if update_fields_set is not None and "details" in update_fields_set:
                        update_fields_set.add("source")
            if not self.token_prefix:
                raw_prefix = self.details.get("token_prefix")
                if raw_prefix:
                    self.token_prefix = str(raw_prefix).replace("\x00", "").strip()[:24]
                    if update_fields_set is not None and "details" in update_fields_set:
                        update_fields_set.add("token_prefix")
            if not self.remote_ip:
                raw_ip = self.details.get("remote_ip") or self.details.get("ip")
                if raw_ip:
                    self.remote_ip = str(raw_ip).replace("\x00", "").strip()[:64]
                    if update_fields_set is not None and "details" in update_fields_set:
                        update_fields_set.add("remote_ip")
            if update_fields_set is not None:
                kwargs["update_fields"] = list(update_fields_set)
        super().save(*args, **kwargs)


class StarredMaterial(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="starred_materials")
    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="starred_by")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "-created_at"], name="star_user_created_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["user", "material"], name="unique_user_starred_material"),
        ]

    def __str__(self):
        return f"Star({self.user_id}, {self.material_id})"


class RecentMaterialAccess(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recent_material_accesses"
    )
    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="recent_accesses")
    accessed_at = models.DateTimeField(default=timezone.now)
    last_page = models.PositiveIntegerField(null=True, blank=True)
    last_scale = models.CharField(max_length=24, blank=True, default="")
    last_version = models.ForeignKey(
        "MaterialVersion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    progress_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-accessed_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "-accessed_at"], name="recent_user_accessed_idx"),
            models.Index(fields=["-accessed_at"], name="recent_accessed_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["user", "material"], name="unique_user_recent_material"),
        ]

    def __str__(self):
        return f"Recent({self.user_id}, {self.material_id})"

    @classmethod
    def record(cls, user, material, *, accessed_at=None):
        return cls.objects.update_or_create(
            user=user,
            material=material,
            defaults={"accessed_at": accessed_at if accessed_at is not None else timezone.now()},
        )

    @classmethod
    def record_reading_progress(cls, user, material, *, page, scale="", version=None, updated_at=None):
        now = updated_at if updated_at is not None else timezone.now()
        return cls.objects.update_or_create(
            user=user,
            material=material,
            defaults={
                "last_page": page,
                "last_scale": (scale or "")[:24],
                "last_version": version,
                "progress_updated_at": now,
            },
        )


class SavedFilter(models.Model):
    class Scope(models.TextChoices):
        HOME = "home", "资料检索"
        PUBLICATIONS = "publications", "已发表成果"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saved_filters")
    scope = models.CharField(max_length=24, choices=Scope.choices, default=Scope.HOME, db_index=True)
    name = models.CharField(max_length=80)
    query_string = models.TextField(blank=True)
    query_params = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "-updated_at"], name="savedfilter_user_upd_idx"),
            models.Index(fields=["user", "scope", "-updated_at"], name="savedfilter_user_scope_upd_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["user", "scope", "name"], name="unique_user_scoped_saved_filter"),
        ]

    def __str__(self):
        return self.name


class MaterialAnnotation(models.Model):
    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="annotations")
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="replies",
    )
    version = models.ForeignKey(
        MaterialVersion, null=True, blank=True, on_delete=models.SET_NULL, related_name="annotations"
    )
    version_number = models.PositiveIntegerField(default=1)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="material_annotations"
    )
    edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    location_hint = models.CharField(max_length=120, blank=True, default="")
    body = models.TextField()
    is_resolved = models.BooleanField(default=False)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_material_annotations",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [
            models.Index(fields=["material", "created_at"], name="annot_mat_created_idx"),
            models.Index(fields=["material", "version_number"], name="annot_mat_vernum_idx"),
            models.Index(fields=["material", "is_resolved"], name="annot_mat_resolved_idx"),
        ]

    def __str__(self):
        return f"Annotation({self.material_id} v{self.version_number})"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields_set = set(update_fields)
            if self.version_id and ("version" in update_fields_set or "version_id" in update_fields_set):
                self.version_number = self.version.version_number
                update_fields_set.add("version_number")
                kwargs["update_fields"] = list(update_fields_set)
        elif self.version_id:
            self.version_number = self.version.version_number
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if self.version_id and self.material_id and self.version.material_id != self.material_id:
            raise ValidationError({"version": "批注所选版本不属于当前资料。"})
        if self.parent_id:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({"parent": "批注不能回复自身。"})
            if self.material_id and self.parent.material_id != self.material_id:
                raise ValidationError({"parent": "回复批注必须属于同一资料。"})
            if self.parent.parent_id is not None:
                raise ValidationError({"parent": "批注最多支持一层回复。"})


class MaterialRelationQuerySet(models.QuerySet):
    def for_material(self, material):
        material_id = material.pk if isinstance(material, models.Model) else material
        return self.filter(models.Q(from_material_id=material_id) | models.Q(to_material_id=material_id))

    def for_accessible(self, material, accessible_queryset):
        material_id = material.pk if isinstance(material, models.Model) else material
        return self.filter(
            models.Q(from_material_id=material_id, to_material__in=accessible_queryset)
            | models.Q(to_material_id=material_id, from_material__in=accessible_queryset)
        ).select_related("from_material", "to_material", "created_by")


class MaterialRelation(models.Model):
    class RelationType(models.TextChoices):
        PAPER_DATASET = "paper_dataset", "论文 ↔ 数据集"
        PAPER_CODE = "paper_code", "论文 ↔ 代码/脚本"
        PAPER_SLIDES = "paper_slides", "论文 ↔ 汇报/幻灯片"
        THESIS_CODE = "thesis_code", "学位论文 ↔ 代码/数据"
        THESIS_SLIDES = "thesis_slides", "学位论文 ↔ 答辩汇报"
        PROJECT_DOC = "project_doc", "项目 ↔ 申报/合同/结项"
        PATENT_PAPER = "patent_paper", "专利 ↔ 论文/交底书"
        PATENT_TRANSFER = "patent_transfer", "专利 ↔ 转让/代理合同"
        COURSE_MATERIAL = "course_material", "课程 ↔ 考核/归档材料"
        CITES = "cites", "引用"
        EXTENDS = "extends", "扩展"
        REBUTTAL = "rebuttal", "反驳/回应"
        SUPERSEDES = "supersedes", "替代"
        RELATED = "related", "相关资料"

    from_material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="outgoing_relations")
    to_material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="incoming_relations")
    relation_type = models.CharField(max_length=32, choices=RelationType.choices, default=RelationType.RELATED)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_material_relations",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = MaterialRelationQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["to_material", "-created_at"], name="matrel_to_created_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(from_material=models.F("to_material")), name="matrel_no_self_loop"
            ),
            models.UniqueConstraint(
                Least("from_material", "to_material"),
                Greatest("from_material", "to_material"),
                name="uniq_material_relation_undirected",
            ),
        ]

    def __str__(self):
        return f"Relation({self.from_material_id} -> {self.to_material_id}: {self.relation_type})"

    def clean(self):
        super().clean()
        if self.from_material_id and self.to_material_id:
            if self.from_material_id == self.to_material_id:
                raise ValidationError("资料不能与自身建立关联。")
            existing = type(self).objects.filter(
                models.Q(from_material_id=self.from_material_id, to_material_id=self.to_material_id)
                | models.Q(from_material_id=self.to_material_id, to_material_id=self.from_material_id)
            )
            if self.pk:
                existing = existing.exclude(pk=self.pk)
            if existing.exists():
                raise ValidationError("这两条资料之间已存在关联。")

    @classmethod
    def link(cls, from_material, to_material, *, relation_type=RelationType.RELATED, created_by=None):
        if from_material.pk is None or to_material.pk is None:
            raise ValidationError("关联资料必须已保存。")
        if from_material.pk == to_material.pk:
            raise ValidationError("资料不能与自身建立关联。")
        pair_filter = models.Q(from_material=from_material, to_material=to_material) | models.Q(
            from_material=to_material, to_material=from_material
        )
        with transaction.atomic():
            list(
                Material.objects.select_for_update()
                .filter(pk__in=sorted((from_material.pk, to_material.pk)))
                .order_by("pk")
            )
            existing = cls.objects.filter(pair_filter).order_by("pk").first()
            if existing is not None:
                return existing, False
            try:
                with transaction.atomic():
                    relation = cls.objects.create(
                        from_material=from_material,
                        to_material=to_material,
                        relation_type=relation_type,
                        created_by=created_by,
                    )
                    return relation, True
            except IntegrityError:
                existing = cls.objects.filter(pair_filter).order_by("pk").first()
                if existing is not None:
                    return existing, False
                raise

    @classmethod
    def _default_accessible_base(cls):
        return Material.objects.filter(deleted_at__isnull=True).filter(
            models.Q(folder__isnull=True) | models.Q(folder__deleted_at__isnull=True)
        )

    @classmethod
    def related_materials_for(cls, material, accessible_queryset=None):
        material_id = material.pk if isinstance(material, models.Model) else material
        base_qs = accessible_queryset if accessible_queryset is not None else cls._default_accessible_base()
        outgoing = cls.objects.filter(from_material_id=material_id, to_material_id=models.OuterRef("pk"))
        incoming = cls.objects.filter(to_material_id=material_id, from_material_id=models.OuterRef("pk"))
        return base_qs.exclude(pk=material_id).filter(models.Exists(outgoing) | models.Exists(incoming))

    @classmethod
    def relation_pairs_for(cls, material, accessible_queryset=None):
        material_id = material.pk if isinstance(material, models.Model) else material
        base_qs = accessible_queryset if accessible_queryset is not None else cls._default_accessible_base()
        allowed_subquery = base_qs.exclude(pk=material_id).values("pk")
        relations = (
            cls.objects.for_material(material_id)
            .filter(
                models.Q(from_material_id=material_id, to_material_id__in=allowed_subquery)
                | models.Q(to_material_id=material_id, from_material_id__in=allowed_subquery)
            )
            .select_related(
                "from_material",
                "to_material",
                "from_material__uploaded_by",
                "to_material__uploaded_by",
                "from_material__current_version",
                "to_material__current_version",
                "created_by",
            )
            .defer(
                "from_material__current_version__extracted_text",
                "to_material__current_version__extracted_text",
            )
        )
        pairs = []
        seen_target_ids = set()
        for rel in relations:
            target = rel.to_material if rel.from_material_id == material_id else rel.from_material
            if target.pk in seen_target_ids:
                continue
            seen_target_ids.add(target.pk)
            pairs.append((rel, target))
        return pairs


PAT_TOKEN_PREFIX = "ti_pat_"
PAT_VALID_SCOPES = ("read", "write", "delete")
PAT_DEFAULT_SCOPES = ["read"]
PAT_TOKEN_RE = re.compile(r"^ti_pat_([0-9a-f]{8})_[A-Za-z0-9_-]{32,}$")


def hash_pat_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def parse_pat_prefix(raw_token: str) -> str | None:
    if not isinstance(raw_token, str):
        return None
    match = PAT_TOKEN_RE.fullmatch(raw_token.strip())
    if not match:
        return None
    return f"{PAT_TOKEN_PREFIX}{match.group(1)}"


def generate_pat_secrets() -> tuple[str, str, str]:
    prefix = f"{PAT_TOKEN_PREFIX}{secrets.token_hex(4)}"
    raw_token = f"{prefix}_{secrets.token_urlsafe(32)}"
    return raw_token, prefix, hash_pat_token(raw_token)


def normalize_pat_scopes(scopes) -> list[str]:
    if not isinstance(scopes, (list, tuple)):
        raise ValidationError({"scopes": "权限范围必须是列表。"})
    seen = set()
    normalized = []
    for scope in scopes:
        if not isinstance(scope, str) or scope not in PAT_VALID_SCOPES:
            raise ValidationError({"scopes": f"不支持的权限范围：{scope}"})
        if scope not in seen:
            seen.add(scope)
            normalized.append(scope)
    if not normalized:
        raise ValidationError({"scopes": "请至少选择一个权限范围。"})
    return normalized


class PersonalAccessToken(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="personal_access_tokens",
    )
    name = models.CharField(max_length=100)
    prefix = models.CharField(max_length=15, unique=True)
    token_hash = models.CharField(max_length=64, unique=True)
    scopes = models.JSONField(default=list)
    allowed_groups = models.ManyToManyField(
        ArchiveGroup,
        blank=True,
        related_name="scoped_tokens",
        verbose_name="授权项目组",
    )
    allowed_cidrs = models.JSONField(default=list, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "revoked_at", "-created_at"], name="pat_user_revoked_idx"),
            models.Index(fields=["expires_at"], name="pat_expires_idx"),
        ]

    def __str__(self):
        return f"{self.name} ({self.prefix})"

    def clean(self):
        super().clean()
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValidationError({"name": "令牌名称不能为空。"})
        self.scopes = normalize_pat_scopes(self.scopes)

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def is_expired(self, *, now=None) -> bool:
        if self.expires_at is None:
            return False
        current = now or timezone.now()
        return self.expires_at <= current

    def is_active(self, *, now=None) -> bool:
        return not self.is_revoked and not self.is_expired(now=now)

    def has_scope(self, scope: str) -> bool:
        return isinstance(self.scopes, list) and scope in self.scopes

    def configured_allowed_group_ids(self) -> set[int]:
        return {group.pk for group in self.allowed_groups.all()}

    @property
    def is_group_scoped(self) -> bool:
        return bool(self.configured_allowed_group_ids())

    def verify_token(self, raw_token: str) -> bool:
        if not isinstance(raw_token, str) or not self.token_hash:
            return False
        candidate_hash = hash_pat_token(raw_token.strip())
        return hmac.compare_digest(self.token_hash, candidate_hash)

    def revoke(self, *, now=None) -> bool:
        if self.revoked_at is not None:
            return False
        self.revoked_at = now or timezone.now()
        self.save(update_fields=["revoked_at"])
        return True

    @classmethod
    def revoke_all_active_for_user(cls, user, *, now=None) -> tuple[list[int], list[str]]:
        current = now or timezone.now()
        with transaction.atomic():
            active_tokens = list(
                cls.objects.select_for_update()
                .filter(user=user, revoked_at__isnull=True)
                .filter(models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=current))
                .order_by("pk")
            )
            if not active_tokens:
                return [], []
            token_ids = [tok.pk for tok in active_tokens]
            prefixes = [tok.prefix for tok in active_tokens]
            cls.objects.filter(pk__in=token_ids).update(revoked_at=current)
            return token_ids, prefixes

    @classmethod
    def create_token(
        cls,
        *,
        user,
        name: str,
        scopes=None,
        expires_at=None,
        allowed_groups=None,
        allowed_cidrs=None,
    ) -> tuple["PersonalAccessToken", str]:
        from django.contrib.auth import get_user_model

        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise ValidationError({"name": "令牌名称不能为空。"})
        normalized_scopes = normalize_pat_scopes(list(PAT_DEFAULT_SCOPES) if scopes is None else list(scopes))
        groups_list = list(allowed_groups) if allowed_groups is not None else []
        cidrs_list = list(allowed_cidrs) if allowed_cidrs is not None else []
        limit = max(1, int(getattr(settings, "MAX_ACTIVE_PATS_PER_USER", 50)))
        user_model = get_user_model()
        for _ in range(5):
            raw_token, prefix, token_hash = generate_pat_secrets()
            try:
                with transaction.atomic():
                    user_model.objects.select_for_update().get(pk=user.pk)
                    now = timezone.now()
                    active_count = (
                        cls.objects.filter(user=user, revoked_at__isnull=True)
                        .filter(models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now))
                        .count()
                    )
                    if active_count >= limit:
                        raise ValidationError(
                            {"name": f"单个用户最多同时保有 {limit} 个有效访问令牌，请先吊销不再使用的旧令牌。"}
                        )
                    token = cls.objects.create(
                        user=user,
                        name=cleaned_name[:100],
                        prefix=prefix,
                        token_hash=token_hash,
                        scopes=normalized_scopes,
                        allowed_cidrs=cidrs_list,
                        expires_at=expires_at,
                    )
                    if groups_list:
                        token.allowed_groups.set(groups_list)
                return token, raw_token
            except IntegrityError:
                continue
        raise IntegrityError("Could not generate unique PersonalAccessToken prefix.")


class Notification(models.Model):
    class Kind(models.TextChoices):
        RESEARCH = "research", "科研协作"
        SUBSCRIPTION = "subscription", "检索订阅"
        MENTION = "mention", "提及"
        ANNOTATION_REPLY = "annotation_reply", "批注回复"
        REVIEW_ASSIGNED = "review_assigned", "指派审阅"
        LIFECYCLE_CHANGED = "lifecycle_changed", "状态变更"
        OWNERSHIP_TRANSFERRED = "ownership_transferred", "所有权移交"
        PROCESSING_FAILED = "processing_failed", "解析失败"
        REVIEW_DUE_SOON = "review_due_soon", "审阅即将到期"
        REVIEW_OVERDUE = "review_overdue", "审阅已逾期"

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="triggered_notifications",
    )
    group = models.ForeignKey(
        ArchiveGroup,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    material = models.ForeignKey(
        Material,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    kind = models.CharField(max_length=48)
    dedup_key = models.CharField(max_length=120, blank=True, default="")
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True, default="")
    link_url = models.CharField(max_length=500, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["recipient", "is_read", "-created_at"], name="notif_recip_read_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["recipient", "dedup_key"],
                condition=~models.Q(dedup_key=""),
                name="uniq_notif_recipient_dedup_key",
            ),
        ]

    def __str__(self):
        return f"Notification(recipient={self.recipient_id}, kind={self.kind}, read={self.is_read})"

    def get_kind_display(self) -> str:
        """Return localized label for Notification.kind without requiring a schema migration."""
        return dict(self.Kind.choices).get(self.kind, self.kind)


class NotificationWebhook(models.Model):
    class Provider(models.TextChoices):
        GENERIC_JSON = "generic_json", "Generic JSON"
        WECOM = "wecom", "WeCom"
        FEISHU = "feishu", "Feishu"
        DINGTALK = "dingtalk", "DingTalk"

    name = models.CharField(max_length=120)
    provider = models.CharField(
        max_length=24,
        choices=Provider.choices,
        default=Provider.GENERIC_JSON,
    )
    url = models.URLField(max_length=500)
    secret = models.CharField(max_length=512, blank=True, default="")
    group = models.ForeignKey(
        ArchiveGroup,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    event_types = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_dispatched_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return f"{self.name} ({self.provider})"

    def save(self, *args, **kwargs):
        from .services.crypto import encrypt_secret, is_encrypted_secret, resolve_webhook_secret_key

        update_fields = kwargs.get("update_fields")
        should_encrypt = update_fields is None or "secret" in update_fields
        if should_encrypt and self.secret and not is_encrypted_secret(self.secret):
            key = resolve_webhook_secret_key(settings)
            self.secret = encrypt_secret(self.secret, key=key, purpose="webhook")
        super().save(*args, **kwargs)

    def get_secret(self) -> str:
        from .services.crypto import decrypt_secret, is_encrypted_secret, resolve_webhook_decryption_keys

        raw = str(self.secret or "")
        if not raw:
            return ""
        if is_encrypted_secret(raw):
            keys = resolve_webhook_decryption_keys(settings)
            return decrypt_secret(raw, keys=keys, purpose="webhook")
        return raw


class SearchSynonym(models.Model):
    term = models.CharField(max_length=120, unique=True)
    synonyms = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["term", "pk"]

    def __str__(self):
        return self.term


class UserSession(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="active_sessions",
    )
    session_key = models.CharField(max_length=64, unique=True)
    user_agent = models.CharField(max_length=255, blank=True, default="")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    device_label = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_seen_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "-last_seen_at"], name="usess_user_seen_idx"),
            models.Index(fields=["revoked_at", "last_seen_at"], name="usess_rev_seen_idx"),
        ]

    def __str__(self):
        return f"UserSession(user={self.user_id}, key={self.session_key[:8]})"


class UserTOTPDevice(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="totp_device",
    )
    secret_encrypted = models.CharField(max_length=255)
    is_confirmed = models.BooleanField(default=False)
    recovery_codes_hashes = models.JSONField(default=list, blank=True)
    last_verified_step = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"UserTOTPDevice(user={self.user_id}, confirmed={self.is_confirmed})"


class ExternalIdentity(models.Model):
    provider = models.CharField(max_length=32, default="oidc")
    issuer = models.CharField(max_length=512)
    subject = models.CharField(max_length=255)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="external_identities",
    )
    email_at_link = models.EmailField(blank=True, default="")
    last_login_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["provider", "issuer", "subject"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "issuer", "subject"],
                name="uniq_external_identity_subject",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "provider"], name="ext_id_user_prov_idx"),
        ]

    def __str__(self):
        return f"ExternalIdentity({self.provider}:{self.issuer}:{self.subject} -> {self.user_id})"


class ExternalShareLink(models.Model):
    token_hash = models.CharField(max_length=64, unique=True)
    token_prefix = models.CharField(max_length=16, blank=True, default="")
    material = models.ForeignKey(
        Material,
        on_delete=models.CASCADE,
        related_name="external_share_links",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="created_share_links",
    )
    label = models.CharField(max_length=120, blank=True, default="")
    passcode_hash = models.CharField(max_length=255, blank=True, default="")
    expires_at = models.DateTimeField()
    max_views = models.PositiveIntegerField(null=True, blank=True)
    view_count = models.PositiveIntegerField(default=0)
    allow_download = models.BooleanField(default=True)
    is_revoked = models.BooleanField(default=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="revoked_share_links",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_accessed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["material", "is_revoked"], name="share_mat_rev_idx"),
        ]

    def __str__(self):
        return f"ExternalShareLink(material={self.material_id}, prefix={self.token_prefix})"


class ChunkedUploadSession(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "进行中"
        COMPLETING = "completing", "合并中"
        COMPLETED = "completed", "已完成"
        ABORTED = "aborted", "已中止"
        EXPIRED = "expired", "已过期"

    upload_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="chunked_upload_sessions",
    )
    group = models.ForeignKey(
        ArchiveGroup,
        on_delete=models.CASCADE,
        related_name="chunked_upload_sessions",
    )
    folder = models.ForeignKey(
        Folder,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    material = models.ForeignKey(
        Material,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    filename = models.CharField(max_length=255)
    total_size = models.BigIntegerField()
    chunk_size = models.PositiveIntegerField()
    total_chunks = models.PositiveIntegerField()
    expected_sha256 = models.CharField(max_length=64, blank=True, default="")
    received_chunks = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "status", "-created_at"], name="chunkup_user_stat_idx"),
            models.Index(fields=["status", "expires_at"], name="chunkup_stat_exp_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(total_size__gte=0), name="chunkup_total_size_nonneg"),
        ]

    def __str__(self):
        return f"ChunkedUploadSession({self.upload_id}, {self.filename}, {self.status})"


def _on_material_annotation_changed(sender, instance, **kwargs):
    material_id = getattr(instance, "material_id", None)
    if not material_id:
        return

    def _trigger(mid=material_id):
        from .services.search import reindex_material_after_annotation_change

        reindex_material_after_annotation_change(mid)

    transaction.on_commit(_trigger)


def _on_folder_post_save(sender, instance, created, **kwargs):
    if created or not getattr(instance, "_needs_search_reindex", False):
        return
    folder_id = instance.pk
    if not folder_id:
        return

    def _trigger(fid=folder_id):
        from .services.search import reindex_folder_subtree_materials

        reindex_folder_subtree_materials(fid)

    transaction.on_commit(_trigger)


models.signals.post_save.connect(
    _on_material_annotation_changed,
    sender=MaterialAnnotation,
    dispatch_uid="library_annotation_save_reindex",
)
models.signals.post_delete.connect(
    _on_material_annotation_changed,
    sender=MaterialAnnotation,
    dispatch_uid="library_annotation_delete_reindex",
)
models.signals.post_save.connect(
    _on_folder_post_save,
    sender=Folder,
    dispatch_uid="library_folder_save_reindex",
)


class DeliveryCheck(models.Model):
    """Append-only evidence for one requirement, scoped to a particular source version."""

    class Kind(models.TextChoices):
        FINAL = "final", "定稿文件"
        SOURCE = "source", "来源与书目"
        CODE = "code", "代码与环境"
        DATA = "data", "实验数据"
        SLIDES = "slides", "汇报材料"

    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="delivery_checks")
    version = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    evidence = models.ForeignKey(MaterialVersion, on_delete=models.SET_NULL, related_name="+", null=True)
    note = models.CharField(max_length=500, blank=True)
    waived = models.BooleanField(default=False)
    gap = models.BooleanField(default=False, db_default=False)
    fingerprint = models.CharField(max_length=64)
    required = models.BooleanField(default=False)
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-pk"]
        indexes = [models.Index(fields=["material", "kind", "-id"], name="delivery_latest_idx")]


class RevisionResponse(models.Model):
    class Decision(models.TextChoices):
        OPEN = "open", "待复审"
        RETURNED = "returned", "退回修改"
        ACCEPTED = "accepted", "已通过"

    annotation = models.ForeignKey(MaterialAnnotation, on_delete=models.CASCADE, related_name="revision_responses")
    version = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE)
    response = models.TextField(max_length=3000)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    decision = models.CharField(max_length=12, choices=Decision.choices, default=Decision.OPEN)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    reviewed_at = models.DateTimeField(null=True)
    feedback = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["annotation", "version"], condition=models.Q(decision="open"), name="unique_pending_revision"
            )
        ]


class ExperimentRecord(models.Model):
    version = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE, related_name="experiments")
    code = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE, related_name="+")
    dataset = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE, related_name="+")
    output = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE, related_name="+")
    commit = models.CharField("代码提交号", max_length=80)
    environment = models.TextField("运行环境与依赖", max_length=2000)
    parameters = models.TextField("参数与执行步骤", max_length=4000)
    seed = models.CharField("随机种子（确定性实验可填无）", max_length=100)
    result = models.TextField("结果与复现标准", max_length=2000)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+")
    verified_at = models.DateTimeField(null=True)
    verification = models.CharField(max_length=500, blank=True)
    reproduced = models.BooleanField(null=True)

    class Meta:
        ordering = ["-pk"]


class ReadingMeeting(models.Model):
    group = models.ForeignKey(ArchiveGroup, on_delete=models.CASCADE)
    version = models.ForeignKey(MaterialVersion, on_delete=models.CASCADE)
    title = models.CharField("组会主题", max_length=160)
    date = models.DateField("会议日期")
    presenter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    pages = models.CharField("导读页码或章节", max_length=100)
    questions = models.TextField("讨论问题", max_length=2000)
    organizer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    conclusion = models.TextField(max_length=3000, blank=True)
    follow_up = models.CharField(max_length=500, blank=True)
    closed_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-date", "-pk"]


class ResearchHandover(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "待接收"
        ACCEPTED = "accepted", "已接收"
        COMPLETED = "completed", "已移交"
        CANCELLED = "cancelled", "已撤销"

    group = models.ForeignKey(ArchiveGroup, on_delete=models.CASCADE)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    manager = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    manifest = models.JSONField(default=list)
    state = models.CharField(max_length=12, choices=State.choices, default=State.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["group", "owner"],
                condition=models.Q(state__in=["pending", "accepted"]),
                name="one_active_handover",
            )
        ]


class QualityDecision(models.Model):
    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="quality_decisions")
    issue = models.CharField(max_length=20)
    reason = models.CharField(max_length=300)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewed_at = models.DateTimeField(auto_now_add=True)
    snapshot = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["material", "issue", "snapshot"], name="quality_decision_idx")]


class MeetingTask(models.Model):
    meeting = models.ForeignKey(ReadingMeeting, on_delete=models.CASCADE, related_name="tasks")
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    description = models.CharField(max_length=500)
    deadline = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True)
    cancelled = models.BooleanField(default=False)

    class Meta:
        ordering = ["deadline", "pk"]
        indexes = [models.Index(fields=["assignee", "closed_at", "deadline"], name="meeting_task_queue")]


class FilterSubscription(models.Model):
    last_success = models.DateTimeField(null=True)
    failed_at = models.DateTimeField(null=True)
    backlog = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(default=timezone.now)
    saved_filter = models.OneToOneField(SavedFilter, on_delete=models.CASCADE, related_name="subscription")
    next_run = models.DateTimeField(db_index=True)
    last_run = models.DateTimeField()
    weekly = models.BooleanField(default=True)


class SubscriptionHit(models.Model):
    subscription = models.ForeignKey(FilterSubscription, on_delete=models.CASCADE, related_name="hits")
    material = models.ForeignKey(Material, on_delete=models.CASCADE)
    version_key = models.PositiveBigIntegerField(default=0)
    delivered_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["subscription", "material", "version_key"], name="unique_subscription_hit")
        ]
        indexes = [models.Index(fields=["subscription", "delivered_at"], name="subscription_batch_idx")]


class ProjectPlanItem(models.Model):
    class Status(models.TextChoices):
        TODO = "todo", "待开始"
        DOING = "doing", "进行中"
        DONE = "done", "已完成"
        CANCELLED = "cancelled", "已取消"

    group = models.ForeignKey(ArchiveGroup, on_delete=models.CASCADE)
    title = models.CharField("标题", max_length=160)
    description = models.TextField("说明", max_length=2000, blank=True)
    start_date = models.DateField("开始日期")
    deadline = models.DateField("截止日期")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.TODO)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True
        ordering = ["deadline", "pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(start_date__lte=models.F("deadline")), name="%(class)s_dates"),
        ]
        indexes = [models.Index(fields=["group", "status", "deadline"], name="%(class)s_queue")]

    def __str__(self):
        return self.title


class ProjectMilestone(ProjectPlanItem):
    pass


class ProjectTask(ProjectPlanItem):
    class Priority(models.IntegerChoices):
        HIGH = 1, "高"
        NORMAL = 2, "中"
        LOW = 3, "低"

    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name="负责人")
    milestone = models.ForeignKey(
        ProjectMilestone, null=True, blank=True, on_delete=models.RESTRICT, related_name="tasks", verbose_name="里程碑"
    )
    priority = models.PositiveSmallIntegerField("优先级", choices=Priority.choices, default=Priority.NORMAL)
    dependencies = models.ManyToManyField(
        "self", symmetrical=False, blank=True, related_name="dependents", verbose_name="前置任务"
    )


class DeliveryFollowUp(models.Model):
    """A task follows a single recorded gap. Its completion never certifies evidence."""

    gap = models.OneToOneField(DeliveryCheck, on_delete=models.CASCADE, related_name="follow_up")
    task = models.OneToOneField(ProjectTask, on_delete=models.CASCADE, related_name="delivery_follow_up")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)


class DeliveryCandidate(models.Model):
    """One suggested attachment per completion, independent of the lead's formal check."""

    follow_up = models.ForeignKey(DeliveryFollowUp, on_delete=models.CASCADE, related_name="candidates")
    version = models.ForeignKey(MaterialVersion, null=True, on_delete=models.SET_NULL, related_name="+")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    completed_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["follow_up", "completed_at"], name="delivery_candidate_completion"),
        ]


class ProjectTarget(models.Model):
    group = models.ForeignKey(ArchiveGroup, on_delete=models.CASCADE)
    year = models.PositiveSmallIntegerField("年度")
    category = models.CharField("成果类型", max_length=20, choices=Material.RecordType.choices)
    quantity = models.PositiveIntegerField("目标数量")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "year", "category"], name="project_target_year_category"),
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="project_target_positive"),
        ]
