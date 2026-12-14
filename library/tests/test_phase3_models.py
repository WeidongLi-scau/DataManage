from datetime import timedelta
import importlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace

from django.apps import apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    ArchiveGroup,
    AuditLog,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialRelation,
    MaterialVersion,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    UserAccountState,
)
from ..permissions import accessible_materials
from ..services.folders import create_folder
from ..services.uploads import create_version


class Phase3ModelsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.staff = users.objects.create_user(
            "p3-staff",
            password="Safe-password-!2026",
            is_staff=True,
        )
        cls.member = users.objects.create_user(
            "p3-member",
            password="Safe-password-!2026",
        )
        cls.outsider = users.objects.create_user(
            "p3-outsider",
            password="Safe-password-!2026",
        )
        for user in (cls.staff, cls.member, cls.outsider):
            UserAccountState.objects.create(user=user, must_change_password=False)

        cls.group_shared = ArchiveGroup.objects.create(name="阶段三协同组")
        cls.group_shared.members.add(cls.staff, cls.member)
        cls.group_shared.managers.add(cls.staff)

        cls.group_private = ArchiveGroup.objects.create(name="阶段三保密组")
        cls.group_private.members.add(cls.staff)
        cls.group_private.managers.add(cls.staff)

        cls.shared_folder = create_folder(cls.group_shared, None, "共享目录", cls.staff)
        cls.private_folder = create_folder(cls.group_private, None, "保密目录", cls.staff)
        cls.category = MaterialCategory.objects.create(name="数据集")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        media_override = override_settings(MEDIA_ROOT=Path(self.directory.name), MEILI_ENABLED=False)
        media_override.enable()
        self.addCleanup(media_override.disable)

    def _create_material(
        self,
        *,
        title="实验记录",
        group=None,
        folder=None,
        uploaded_by=None,
        with_version=True,
    ):
        target_group = group or self.group_shared
        target_folder = folder or (self.shared_folder if target_group == self.group_shared else self.private_folder)
        owner = uploaded_by or self.staff
        material = Material.objects.create(
            title=title,
            description="Phase 3 模型测试资料",
            folder=target_folder,
            category=self.category,
            uploaded_by=owner,
        )
        material.groups.add(target_group)
        if with_version:
            uploaded = SimpleUploadedFile(f"{title}.txt", b"sample-content", content_type="text/plain")
            version = create_version(material=material, uploaded_file=uploaded, user=owner, version_number=1)
            version.status = MaterialVersion.Status.READY
            version.save(update_fields=["status"])
            material.current_version = version
            material.save(update_fields=["current_version"])
        return material

    def _delete_material(self, material):
        if material.current_version_id:
            material.current_version = None
            material.save(update_fields=["current_version"])
        material.delete()

    def test_starred_material_constraints_ordering_cascade_and_permissions(self):
        m1 = self._create_material(title="星标资料一")
        m2 = self._create_material(title="星标资料二")
        m_private = self._create_material(title="保密星标资料", group=self.group_private)

        s1 = StarredMaterial.objects.create(user=self.member, material=m1)
        s2 = StarredMaterial.objects.create(user=self.member, material=m2)
        StarredMaterial.objects.create(user=self.member, material=m_private)
        self.assertIn(str(self.member.pk), str(s1))

        # Unique constraint per (user, material)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StarredMaterial.objects.create(user=self.member, material=m1)

        # Different user can star the same material
        s_other = StarredMaterial.objects.create(user=self.staff, material=m1)
        self.assertEqual(s_other.material_id, m1.id)

        # Ordering is newest first (-created_at, -pk)
        stars = list(StarredMaterial.objects.filter(user=self.member, material__in=[m1, m2]))
        self.assertEqual([stars[0].pk, stars[1].pk], [s2.pk, s1.pk])

        # Index exists
        index_names = {idx.name for idx in StarredMaterial._meta.indexes}
        self.assertIn("star_user_created_idx", index_names)

        # Permission & soft-delete concealment via accessible_materials
        visible = StarredMaterial.objects.filter(
            user=self.member,
            material__in=accessible_materials(self.member),
        ).values_list("material_id", flat=True)
        self.assertEqual(set(visible), {m1.id, m2.id})

        # Revoke group membership -> m1/m2 hidden for member
        self.group_shared.members.remove(self.member)
        visible_after_revoke = StarredMaterial.objects.filter(
            user=self.member,
            material__in=accessible_materials(self.member),
        ).values_list("material_id", flat=True)
        self.assertEqual(list(visible_after_revoke), [])
        self.group_shared.members.add(self.member)

        # Soft-deleted material or folder is hidden from accessible starred query
        m1.deleted_at = timezone.now()
        m1.save(update_fields=["deleted_at"])
        visible_after_soft_delete = StarredMaterial.objects.filter(
            user=self.member,
            material__in=accessible_materials(self.member),
        ).values_list("material_id", flat=True)
        self.assertEqual(list(visible_after_soft_delete), [m2.id])

        # CASCADE delete on material and user
        self._delete_material(m2)
        self.assertFalse(StarredMaterial.objects.filter(pk=s2.pk).exists())
        temp_user = get_user_model().objects.create_user("temp-star-user", password="Safe-password-!2026")
        s_temp = StarredMaterial.objects.create(user=temp_user, material=m1)
        temp_user.delete()
        self.assertFalse(StarredMaterial.objects.filter(pk=s_temp.pk).exists())

    def test_recent_material_access_record_upsert_ordering_and_cascade(self):
        m1 = self._create_material(title="最近访问一")
        m2 = self._create_material(title="最近访问二")
        t1 = timezone.now() - timedelta(hours=2)
        t2 = timezone.now() - timedelta(hours=1)
        t3 = timezone.now()

        r1, created1 = RecentMaterialAccess.record(self.member, m1, accessed_at=t1)
        self.assertTrue(created1)
        self.assertIn(str(self.member.pk), str(r1))
        r2, created2 = RecentMaterialAccess.record(self.member, m2, accessed_at=t2)
        self.assertTrue(created2)

        ordered = list(RecentMaterialAccess.objects.filter(user=self.member).values_list("material_id", flat=True))
        self.assertEqual(ordered, [m2.id, m1.id])

        # Re-recording m1 updates existing row rather than inserting a duplicate
        r1_updated, created_again = RecentMaterialAccess.record(self.member, m1, accessed_at=t3)
        self.assertFalse(created_again)
        self.assertEqual(r1_updated.pk, r1.pk)
        self.assertEqual(RecentMaterialAccess.objects.filter(user=self.member, material=m1).count(), 1)
        ordered_after = list(
            RecentMaterialAccess.objects.filter(user=self.member).values_list("material_id", flat=True)
        )
        self.assertEqual(ordered_after, [m1.id, m2.id])

        # UniqueConstraint blocks duplicate direct creation
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecentMaterialAccess.objects.create(user=self.member, material=m1)

        # Indexes exist
        index_names = {idx.name for idx in RecentMaterialAccess._meta.indexes}
        self.assertEqual(index_names, {"recent_user_accessed_idx", "recent_accessed_idx"})

        # Soft-delete folder hides recent item in accessible query
        folder = self._create_material(
            title="目录软删测试", folder=create_folder(self.group_shared, None, "可删目录", self.staff)
        )
        RecentMaterialAccess.record(self.member, folder)
        folder.folder.deleted_at = timezone.now()
        folder.folder.save(update_fields=["deleted_at"])
        visible_ids = set(
            RecentMaterialAccess.objects.filter(
                user=self.member,
                material__in=accessible_materials(self.member),
            ).values_list("material_id", flat=True)
        )
        self.assertEqual(visible_ids, {m1.id, m2.id})

        # CASCADE on material delete
        self._delete_material(m1)
        self.assertFalse(RecentMaterialAccess.objects.filter(pk=r1.pk).exists())

    def test_saved_filter_constraints_default_isolation_and_ordering(self):
        f1 = SavedFilter.objects.create(
            user=self.member,
            name="近半年论文",
            query_string="record_type=publication&q=robot",
            query_params={"record_type": "publication", "q": "robot"},
        )
        f2 = SavedFilter.objects.create(
            user=self.member,
            name="待整理数据",
        )
        self.assertEqual(str(f1), "近半年论文")

        # Default dict isolation across instances
        self.assertEqual(f2.query_params, {})
        f2.query_params["only_test"] = True
        f3 = SavedFilter.objects.create(user=self.member, name="空白筛选")
        self.assertEqual(f3.query_params, {})

        # Unique constraint on (user, name)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SavedFilter.objects.create(user=self.member, name="近半年论文")

        # Same name allowed for a different user
        f_other = SavedFilter.objects.create(user=self.staff, name="近半年论文")
        self.assertEqual(f_other.name, "近半年论文")

        # Ordering is -updated_at, -pk
        f1.query_string = "record_type=publication&q=robotics"
        f1.save()
        latest = list(SavedFilter.objects.filter(user=self.member).values_list("pk", flat=True))
        self.assertEqual(latest[0], f1.pk)

        index_names = {idx.name for idx in SavedFilter._meta.indexes}
        self.assertIn("savedfilter_user_upd_idx", index_names)

        # CASCADE on user delete
        temp_user = get_user_model().objects.create_user("temp-filter-user", password="Safe-password-!2026")
        sf_temp = SavedFilter.objects.create(user=temp_user, name="临时筛选")
        temp_user.delete()
        self.assertFalse(SavedFilter.objects.filter(pk=sf_temp.pk).exists())

    def test_material_annotation_version_sync_validation_and_deletion_semantics(self):
        m1 = self._create_material(title="带批注论文")
        m2 = self._create_material(title="其他资料")
        v1 = m1.current_version
        v2 = create_version(
            material=m1,
            uploaded_file=SimpleUploadedFile("v2.txt", b"v2-content", content_type="text/plain"),
            user=self.staff,
            version_number=2,
        )
        v_other = m2.current_version

        temp_author = get_user_model().objects.create_user("annot-author", password="Safe-password-!2026")
        temp_editor = get_user_model().objects.create_user("annot-editor", password="Safe-password-!2026")

        annot = MaterialAnnotation.objects.create(
            material=m1,
            version=v2,
            author=temp_author,
            edited_by=temp_editor,
            body="实验表格第二列需补充误差棒。",
        )
        self.assertEqual(annot.version_number, 2)
        self.assertIn("v2", str(annot))

        # Updating version with update_fields=["version"] still syncs version_number
        annot.version = v1
        annot.save(update_fields=["version"])
        annot.refresh_from_db()
        self.assertEqual(annot.version_number, 1)

        annot.version = v2
        annot.save()
        self.assertEqual(annot.version_number, 2)

        # Cross-material version mismatch fails full_clean()
        bad_annot = MaterialAnnotation(
            material=m1,
            version=v_other,
            author=self.staff,
            body="非法跨资料版本引用",
        )
        with self.assertRaises(ValidationError):
            bad_annot.full_clean()

        # Deleting MaterialVersion preserves annotation & version_number via SET_NULL
        v2.delete()
        annot.refresh_from_db()
        self.assertIsNone(annot.version)
        self.assertEqual(annot.version_number, 2)

        # Deleting author / edited_by preserves annotation via SET_NULL
        temp_author.delete()
        temp_editor.delete()
        annot.refresh_from_db()
        self.assertIsNone(annot.author)
        self.assertIsNone(annot.edited_by)

        # Indexes exist
        index_names = {idx.name for idx in MaterialAnnotation._meta.indexes}
        self.assertEqual(index_names, {"annot_mat_created_idx", "annot_mat_vernum_idx", "annot_mat_resolved_idx"})

        # Deleting material cascades to annotations
        self._delete_material(m1)
        self.assertFalse(MaterialAnnotation.objects.filter(pk=annot.pk).exists())

    def test_material_relation_constraints_bidirectional_lookup_and_permissions(self):
        paper = self._create_material(title="主论文")
        dataset = self._create_material(title="实验数据集")
        code = self._create_material(title="复现脚本")
        secret = self._create_material(title="未授权数据集", group=self.group_private)

        # Self-loop blocked at DB CheckConstraint, full_clean(), and link()
        with self.assertRaises(IntegrityError), transaction.atomic():
            MaterialRelation.objects.create(from_material=paper, to_material=paper)
        with self.assertRaises(ValidationError):
            MaterialRelation(from_material=paper, to_material=paper).full_clean()
        with self.assertRaises(ValidationError):
            MaterialRelation.link(paper, paper)
        with self.assertRaises(ValidationError):
            MaterialRelation.link(paper, Material(title="未保存", uploaded_by=self.staff))

        # Link forward creates edge; reverse link returns existing without duplicating
        rel1, created1 = MaterialRelation.link(
            paper,
            dataset,
            relation_type=MaterialRelation.RelationType.PAPER_DATASET,
            created_by=self.staff,
        )
        self.assertTrue(created1)
        self.assertIn("->", str(rel1))

        rel1_dup, created_dup = MaterialRelation.link(
            dataset,
            paper,
            relation_type=MaterialRelation.RelationType.PAPER_DATASET,
            created_by=self.member,
        )
        self.assertFalse(created_dup)
        self.assertEqual(rel1_dup.pk, rel1.pk)

        # full_clean() rejects both forward and reverse duplicate edges
        with self.assertRaises(ValidationError):
            MaterialRelation(from_material=paper, to_material=dataset).full_clean()
        with self.assertRaises(ValidationError):
            MaterialRelation(from_material=dataset, to_material=paper).full_clean()

        # DB UniqueConstraint rejects same-direction duplicate
        with self.assertRaises(IntegrityError), transaction.atomic():
            MaterialRelation.objects.create(from_material=paper, to_material=dataset)

        # Incoming edge (code -> paper) + secret edge (paper -> secret)
        rel_code, _ = MaterialRelation.link(
            code,
            paper,
            relation_type=MaterialRelation.RelationType.PAPER_CODE,
            created_by=self.member,
        )
        rel_secret, _ = MaterialRelation.link(
            paper,
            secret,
            relation_type=MaterialRelation.RelationType.RELATED,
            created_by=self.staff,
        )

        # Bidirectional lookup for staff (sees dataset, code, secret) vs member (secret concealed)
        staff_related = set(
            MaterialRelation.related_materials_for(paper, accessible_materials(self.staff)).values_list("pk", flat=True)
        )
        self.assertEqual(staff_related, {dataset.pk, code.pk, secret.pk})

        member_related = set(
            MaterialRelation.related_materials_for(paper, accessible_materials(self.member)).values_list(
                "pk", flat=True
            )
        )
        self.assertEqual(member_related, {dataset.pk, code.pk})

        # Symmetric lookup from dataset finds paper
        dataset_related = set(
            MaterialRelation.related_materials_for(dataset, accessible_materials(self.member)).values_list(
                "pk", flat=True
            )
        )
        self.assertEqual(dataset_related, {paper.pk})

        # DB undirected constraint blocks reverse (B, A) edge directly; distinct pair (extra -> paper) is concealed if unauthorized
        with self.assertRaises(IntegrityError), transaction.atomic():
            MaterialRelation.objects.create(from_material=dataset, to_material=paper)
        extra_private = self._create_material(title="未授权附录", group=self.group_private)
        rel_extra = MaterialRelation.objects.create(from_material=extra_private, to_material=paper)
        pairs = MaterialRelation.relation_pairs_for(paper, accessible_materials(self.member))
        self.assertEqual({target.pk for _, target in pairs}, {dataset.pk, code.pk})
        self.assertEqual(len(pairs), 2)

        # Outsider sees nothing
        self.assertEqual(
            list(MaterialRelation.related_materials_for(paper, accessible_materials(self.outsider))),
            [],
        )
        self.assertEqual(
            MaterialRelation.relation_pairs_for(paper, accessible_materials(self.outsider)),
            [],
        )

        # QuerySet helpers
        self.assertEqual(
            set(MaterialRelation.objects.for_material(paper).values_list("pk", flat=True)),
            {
                rel1.pk,
                rel_code.pk,
                rel_secret.pk,
                rel_extra.pk,
            },
        )
        accessible_rel_ids = set(
            MaterialRelation.objects.for_accessible(paper, accessible_materials(self.member)).values_list(
                "pk", flat=True
            )
        )
        self.assertNotIn(rel_secret.pk, accessible_rel_ids)
        self.assertIn(rel1.pk, accessible_rel_ids)
        self.assertIn(rel_code.pk, accessible_rel_ids)

        # Soft-deleting dataset conceals it from related_materials_for and relation_pairs_for
        dataset.deleted_at = timezone.now()
        dataset.save(update_fields=["deleted_at"])
        self.assertEqual(
            set(
                MaterialRelation.related_materials_for(paper, accessible_materials(self.member)).values_list(
                    "pk", flat=True
                )
            ),
            {code.pk},
        )

        # created_by SET_NULL & CASCADE on material deletion
        temp_creator = get_user_model().objects.create_user("rel-creator", password="Safe-password-!2026")
        rel_temp, _ = MaterialRelation.link(code, dataset, created_by=temp_creator)
        temp_creator.delete()
        rel_temp.refresh_from_db()
        self.assertIsNone(rel_temp.created_by)

        self._delete_material(code)
        self.assertFalse(MaterialRelation.objects.filter(pk=rel_code.pk).exists())
        self.assertFalse(MaterialRelation.objects.filter(pk=rel_temp.pk).exists())

        index_names = {idx.name for idx in MaterialRelation._meta.indexes}
        self.assertIn("matrel_to_created_idx", index_names)

    def test_audit_log_indexes_ordering_and_actions(self):
        self.assertEqual(AuditLog._meta.ordering, ["-created_at", "-pk"])
        index_fields = {idx.name: idx.fields for idx in AuditLog._meta.indexes}
        self.assertEqual(
            index_fields,
            {
                "audit_action_created_idx": ["action", "-created_at"],
                "audit_actor_created_idx": ["actor", "-created_at"],
                "audit_obj_created_idx": ["object_type", "object_id", "-created_at"],
            },
        )
        log = AuditLog.objects.create(
            actor=self.staff,
            action="material.annotation.create",
            object_type="MaterialAnnotation",
            object_id="1",
            details={"version_number": 1},
        )
        self.assertEqual(log.action, "material.annotation.create")

    def test_makemigrations_has_no_pending_changes(self):
        out = io.StringIO()
        call_command("makemigrations", check=True, dry_run=True, stdout=out)
        self.assertIn("No changes detected", out.getvalue())

    def test_postgres_search_indexes_migration_sqlite_noop_and_mocked_postgresql_sql(self):
        migration_mod = importlib.import_module("library.migrations.0011_postgres_search_indexes")

        # 1. SQLite vendor -> strict no-op for both forward and reverse
        sqlite_calls = []
        sqlite_editor = SimpleNamespace(
            connection=SimpleNamespace(vendor="sqlite", alias="default"),
            execute=sqlite_calls.append,
            quote_name=lambda name: f'"{name}"',
        )
        migration_mod.apply_postgres_search_indexes(apps, sqlite_editor)
        migration_mod.reverse_postgres_search_indexes(apps, sqlite_editor)
        self.assertEqual(sqlite_calls, [])

        # 2. PostgreSQL vendor -> extension + 22 GIN indexes + clean reverse drops
        pg_forward_calls = []
        pg_editor_fwd = SimpleNamespace(
            connection=SimpleNamespace(vendor="postgresql", alias="default"),
            execute=pg_forward_calls.append,
            quote_name=lambda name: f'"{name}"',
        )
        migration_mod.apply_postgres_search_indexes(apps, pg_editor_fwd)

        self.assertEqual(pg_forward_calls[0], "CREATE EXTENSION IF NOT EXISTS pg_trgm;")
        self.assertEqual(len(pg_forward_calls), 1 + len(migration_mod.ALL_INDEX_NAMES))
        for index_name in migration_mod.ALL_INDEX_NAMES:
            self.assertLessEqual(len(index_name), 63)
            self.assertTrue(
                any(f'"{index_name}"' in sql and "CREATE INDEX IF NOT EXISTS" in sql for sql in pg_forward_calls[1:]),
                f"Missing CREATE INDEX IF NOT EXISTS for {index_name}",
            )

        joined_sql = "\n".join(pg_forward_calls)
        self.assertIn("gin_trgm_ops", joined_sql)
        self.assertIn("to_tsvector('simple',", joined_sql)
        self.assertIn("jsonb_path_ops", joined_sql)
        for table_name in (
            "library_material",
            "library_materialversion",
            "library_publicationmetadata",
            "library_journal",
            "library_auditlog",
            "library_archivegroup",
            "library_materialcollection",
            "library_materialcategory",
            "auth_user",
        ):
            self.assertIn(f'"{table_name}"', joined_sql)

        pg_reverse_calls = []
        pg_editor_rev = SimpleNamespace(
            connection=SimpleNamespace(vendor="postgresql", alias="default"),
            execute=pg_reverse_calls.append,
            quote_name=lambda name: f'"{name}"',
        )
        migration_mod.reverse_postgres_search_indexes(apps, pg_editor_rev)
        self.assertEqual(len(pg_reverse_calls), len(migration_mod.ALL_INDEX_NAMES))
        for index_name in migration_mod.ALL_INDEX_NAMES:
            self.assertTrue(
                any(sql == f'DROP INDEX IF EXISTS "{index_name}";' for sql in pg_reverse_calls),
                f"Missing DROP INDEX IF EXISTS for {index_name}",
            )

    def test_phase3_models_registered_in_admin_with_raw_id_fields(self):
        expected_raw_ids = {
            StarredMaterial: ("user", "material"),
            RecentMaterialAccess: ("user", "material"),
            SavedFilter: ("user",),
            MaterialAnnotation: ("material", "version", "author", "edited_by"),
            MaterialRelation: ("from_material", "to_material", "created_by"),
        }
        for model, raw_fields in expected_raw_ids.items():
            self.assertIn(model, admin.site._registry)
            self.assertEqual(tuple(admin.site._registry[model].raw_id_fields), raw_fields)
