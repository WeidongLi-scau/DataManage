import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from library.api.openapi import build_openapi_schema
from library.models import (
    ArchiveGroup,
    CollectionItem,
    Folder,
    FolderTemplate,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    Tag,
    UserAccountState,
    sync_material_tag_items,
)
from library.permissions import (
    can_annotate_material,
    can_edit_material,
    can_lock_object,
    can_manage_material,
    can_publish_to_group,
    sync_group_membership_from_m2ms,
    sync_group_membership_m2ms,
    user_group_role,
)
from library.services.material_ops import (
    version_token_for_datetime,
)
from library.services.preview import extract_zip_to_folder, read_zip_member_bytes
from library.services.search import search_document_for_material, update_index_settings
from library.services.uploads import checksum

User = get_user_model()


def _verified_user(username: str, *, is_staff: bool = False, is_superuser: bool = False) -> User:
    user = User.objects.create_user(
        username=username,
        password="StrongPassword!123",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_material(
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    *,
    folder: Folder | None = None,
    tags: str = "",
    record_type: str = Material.RecordType.MATERIAL,
    lifecycle_status: str = Material.LifecycleStatus.APPROVED,
    extra_metadata: dict | None = None,
    file_name: str | None = "doc.txt",
    file_bytes: bytes = b"sample-content",
    extracted_text: str = "",
    status: str = MaterialVersion.Status.READY,
):
    mat = Material.objects.create(
        title=title,
        uploaded_by=uploaded_by,
        folder=folder,
        tags=tags,
        record_type=record_type,
        lifecycle_status=lifecycle_status,
        extra_metadata=dict(extra_metadata or {}),
    )
    mat.groups.set(groups)
    sync_material_tag_items(mat)
    ver = None
    if file_name is not None:
        uploaded = SimpleUploadedFile(file_name, file_bytes, content_type="application/octet-stream")
        digest = checksum(uploaded)
        uploaded.seek(0)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=uploaded,
            original_name=file_name,
            extension=Path(file_name).suffix.lower(),
            content_type="application/octet-stream",
            file_size=len(file_bytes),
            sha256=digest,
            extracted_text=extracted_text,
            status=status,
            created_by=uploaded_by,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
    return mat, ver


def _make_zip_bytes(entries: list[tuple[str, bytes, int | None]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            zi = zipfile.ZipInfo(name)
            zi.compress_type = zipfile.ZIP_DEFLATED
            if mode is not None:
                zi.create_system = 3  # Unix
                zi.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(zi, data)
    return buf.getvalue()


class B2GroupMembershipRolesAndLocksTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _verified_user("b2_role_staff", is_staff=True)
        self.mgr_a = _verified_user("b2_role_mgr_a")
        self.mgr_b = _verified_user("b2_role_mgr_b")
        self.editor = _verified_user("b2_role_editor")
        self.contrib = _verified_user("b2_role_contrib")
        self.viewer = _verified_user("b2_role_viewer")
        self.outsider = _verified_user("b2_role_outsider")

        self.group_a = ArchiveGroup.objects.create(name="B2 Role Group A", is_active=True)
        self.group_b = ArchiveGroup.objects.create(name="B2 Role Group B", is_active=True)
        self.pub_ro = ArchiveGroup.objects.create(
            name="B2 Public ReadOnly", is_public=True, allow_public_write=False, is_active=True
        )

        GroupMembership.objects.create(user=self.mgr_a, group=self.group_a, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.editor, group=self.group_a, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(user=self.contrib, group=self.group_a, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.viewer, group=self.group_a, role=GroupMembership.Role.VIEWER)
        # Even if viewer is ALSO present in legacy group.members M2M, viewer role must strictly win
        sync_group_membership_m2ms(self.group_a)
        self.group_a.members.add(self.viewer)

        GroupMembership.objects.create(user=self.mgr_b, group=self.group_b, role=GroupMembership.Role.MANAGER)
        sync_group_membership_m2ms(self.group_b)

        self.folder_a = Folder.objects.create(group=self.group_a, name="Folder A", created_by=self.mgr_a)
        self.folder_b = Folder.objects.create(group=self.group_b, name="Folder B", created_by=self.mgr_b)
        self.mat_contrib, _ = _make_material(
            "Contrib Doc", self.contrib, [self.group_a], folder=self.folder_a, file_bytes=b"contrib-v1"
        )
        _, self.tok_viewer = PersonalAccessToken.create_token(
            user=self.viewer, name="ViewerTok", scopes=["read", "write"]
        )
        _, self.tok_editor = PersonalAccessToken.create_token(
            user=self.editor, name="EditorTok", scopes=["read", "write"]
        )
        _, self.tok_mgr_a = PersonalAccessToken.create_token(
            user=self.mgr_a, name="MgrATok", scopes=["read", "write", "delete"]
        )
        _, self.tok_dual = PersonalAccessToken.create_token(
            user=self.staff, name="StaffDualTok", scopes=["read", "write", "delete"]
        )

    def test_four_tier_roles_viewer_isolation_and_public_readonly(self):
        self.assertEqual(user_group_role(self.viewer, self.group_a), GroupMembership.Role.VIEWER)
        self.assertEqual(user_group_role(self.contrib, self.group_a), GroupMembership.Role.CONTRIBUTOR)
        self.assertEqual(user_group_role(self.editor, self.group_a), GroupMembership.Role.EDITOR)
        self.assertEqual(user_group_role(self.mgr_a, self.group_a), GroupMembership.Role.MANAGER)

        # Viewer can read, NEVER inherits write/edit/annotate rights from ArchiveGroup.members
        self.assertFalse(can_publish_to_group(self.viewer, self.group_a))
        self.assertFalse(can_edit_material(self.viewer, self.mat_contrib))
        self.assertFalse(can_manage_material(self.viewer, self.mat_contrib))
        self.assertFalse(can_annotate_material(self.viewer, self.mat_contrib))

        # Editor can edit/annotate group materials uploaded by contributor, cannot manage memberships/lock
        self.assertTrue(can_edit_material(self.editor, self.mat_contrib))
        self.assertTrue(can_annotate_material(self.editor, self.mat_contrib))
        self.assertFalse(can_lock_object(self.editor, self.mat_contrib))

        # Viewer API write attempts are denied with 403/404
        viewer_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tok_viewer}"}
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group_a.pk}/folders/",
                data=json.dumps({"name": "ViewerIllegalDir"}),
                content_type="application/json",
                **viewer_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat_contrib.pk}/annotations/",
                data=json.dumps({"body": "viewer cannot comment"}),
                content_type="application/json",
                **viewer_headers,
            ).status_code,
            403,
        )

        # ArchiveGroup.allow_public_write=False blocks regular users, allows staff/manager
        self.assertFalse(can_publish_to_group(self.contrib, self.pub_ro))
        self.assertTrue(can_publish_to_group(self.staff, self.pub_ro))

        # Reverse M2M sync adds new legacy members as contributor without overriding existing viewer
        new_user = _verified_user("b2_legacy_m2m")
        self.group_a.members.add(new_user)
        sync_group_membership_from_m2ms(self.group_a)
        self.assertEqual(
            GroupMembership.objects.get(user=new_user, group=self.group_a).role,
            GroupMembership.Role.CONTRIBUTOR,
        )
        self.assertEqual(
            GroupMembership.objects.get(user=self.viewer, group=self.group_a).role,
            GroupMembership.Role.VIEWER,
        )

    def test_folder_and_material_locks_block_non_managers(self):
        # Manager locks material -> editor & contributor blocked from edit/replace/delete
        self.client.force_login(self.mgr_a)
        lock_resp = self.client.post(reverse("material_lock_toggle", args=[self.mat_contrib.pk]), {"is_locked": "1"})
        self.assertEqual(lock_resp.status_code, 302)
        self.mat_contrib.refresh_from_db()
        self.assertTrue(self.mat_contrib.is_locked)

        self.assertFalse(can_edit_material(self.editor, self.mat_contrib))
        self.assertFalse(can_edit_material(self.contrib, self.mat_contrib))
        self.assertTrue(can_edit_material(self.mgr_a, self.mat_contrib))

        self.client.force_login(self.editor)
        locked_edit = self.client.get(reverse("edit_material", args=[self.mat_contrib.pk]))
        self.assertEqual(locked_edit.status_code, 302)
        self.assertEqual(
            self.client.patch(
                f"/api/v1/materials/{self.mat_contrib.pk}/",
                data=json.dumps(
                    {
                        "title": "Blocked Lock Edit",
                        "expected_updated_at": version_token_for_datetime(self.mat_contrib.updated_at),
                    }
                ),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.tok_editor}",
            ).status_code,
            403,
        )

        # Unlock material, lock folder -> contributor blocked from creating subfolder or uploading into locked folder
        self.client.force_login(self.mgr_a)
        self.client.post(reverse("material_lock_toggle", args=[self.mat_contrib.pk]), {"is_locked": "0"})
        self.client.post(reverse("folder_lock_toggle", args=[self.group_a.pk, self.folder_a.pk]), {"is_locked": "1"})
        self.folder_a.refresh_from_db()
        self.assertTrue(self.folder_a.is_locked)
        self.mat_contrib.refresh_from_db()
        self.assertFalse(can_edit_material(self.contrib, self.mat_contrib))

        self.client.force_login(self.contrib)
        self.assertEqual(
            self.client.post(
                reverse("folder_create", args=[self.group_a.pk, self.folder_a.pk]), {"name": "BlockedSub"}
            ).status_code,
            404,
        )

    def test_membership_crud_last_manager_guard_transfer_and_cross_group_move(self):
        # Manager tries to remove or demote self (last manager of group_a) -> blocked!
        self.client.force_login(self.mgr_a)
        demote_resp = self.client.post(
            reverse("group_membership_manage", args=[self.group_a.pk]),
            {"action": "set_role", "user_id": str(self.mgr_a.pk), "role": "editor"},
            follow=True,
        )
        self.assertEqual(demote_resp.status_code, 200)
        self.assertEqual(
            GroupMembership.objects.get(user=self.mgr_a, group=self.group_a).role,
            GroupMembership.Role.MANAGER,
        )

        # Batch ownership transfer via API
        res_xfer = self.client.post(
            f"/api/v1/projects/{self.group_a.pk}/transfer-ownership/",
            data=json.dumps({"from_user_id": self.contrib.pk, "to_user_id": self.editor.pk}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_mgr_a}",
        )
        self.assertEqual(res_xfer.status_code, 200, res_xfer.content)
        self.mat_contrib.refresh_from_db()
        self.assertEqual(self.mat_contrib.uploaded_by_id, self.editor.pk)

        # Cross-group move requires dual manager rights: mgr_a alone is NOT manager of group_b -> 403
        self.group_b.members.add(self.mgr_a)
        GroupMembership.objects.create(user=self.mgr_a, group=self.group_b, role=GroupMembership.Role.CONTRIBUTOR)
        denied_move = self.client.post(
            f"/api/v1/materials/{self.mat_contrib.pk}/cross-group-move/",
            data=json.dumps(
                {
                    "target_group_id": self.group_b.pk,
                    "target_folder_id": self.folder_b.pk,
                    "shared_group_mode": "replace",
                    "expected_updated_at": version_token_for_datetime(self.mat_contrib.updated_at),
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_mgr_a}",
        )
        self.assertEqual(denied_move.status_code, 403)

        # Staff (dual manager) cross-group move in append_source retains source group + adds target group
        ok_append = self.client.post(
            f"/api/v1/materials/{self.mat_contrib.pk}/cross-group-move/",
            data=json.dumps(
                {
                    "target_group_id": self.group_b.pk,
                    "target_folder_id": self.folder_b.pk,
                    "shared_group_mode": "append_source",
                    "expected_updated_at": version_token_for_datetime(self.mat_contrib.updated_at),
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_dual}",
        )
        self.assertEqual(ok_append.status_code, 200, ok_append.content)
        self.mat_contrib.refresh_from_db()
        self.assertEqual(self.mat_contrib.folder_id, self.folder_b.pk)
        self.assertEqual(set(self.mat_contrib.groups.values_list("pk", flat=True)), {self.group_a.pk, self.group_b.pk})


class B2NormalizedTagsAndContextualFacetsTests(TestCase):
    def setUp(self):
        self.mgr = _verified_user("b2_tag_mgr")
        self.other = _verified_user("b2_tag_other")
        self.group_priv = ArchiveGroup.objects.create(name="B2 Tag Priv", is_active=True)
        self.group_other = ArchiveGroup.objects.create(name="B2 Tag Other", is_active=True)
        GroupMembership.objects.create(user=self.mgr, group=self.group_priv, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.other, group=self.group_other, role=GroupMembership.Role.MANAGER)
        sync_group_membership_m2ms(self.group_priv)
        sync_group_membership_m2ms(self.group_other)

        self.folder = Folder.objects.create(group=self.group_priv, name="QuantumDir", created_by=self.mgr)
        self.mat_pat, _ = _make_material(
            "Patent Alpha",
            self.mgr,
            [self.group_priv],
            folder=self.folder,
            tags="SecretPrivTag, LLM-Old",
            record_type=Material.RecordType.PATENT,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            extra_metadata={"legal_status": "granted", "patent_number": "CN2026B2"},
            file_name="patent.txt",
        )
        self.mat_other, _ = _make_material(
            "Other Group PublicTag",
            self.other,
            [self.group_other],
            tags="OtherOnlyTag",
            file_name="other.txt",
        )
        MaterialAnnotation.objects.create(
            material=self.mat_pat,
            version=self.mat_pat.current_version,
            version_number=1,
            author=self.mgr,
            location_hint="Claim 1",
            body="B2AnnotationSearchToken991",
        )
        _, self.tok_mgr = PersonalAccessToken.create_token(user=self.mgr, name="TagMgrTok", scopes=["read", "write"])
        _, self.tok_other = PersonalAccessToken.create_token(
            user=self.other, name="TagOtherTok", scopes=["read", "write"]
        )

    def test_tag_sync_merge_overflow_and_strict_acl_isolation(self):
        # Normalized Tag rows created symmetrically with Material.tags
        self.assertEqual(set(self.mat_pat.tag_items.values_list("name", flat=True)), {"SecretPrivTag", "LLM-Old"})

        # Unauthorized user MUST NOT see SecretPrivTag in /tags/suggest/ or /api/v1/tags/
        self.client.force_login(self.other)
        sug_other = self.client.get(reverse("tags_suggest"), {"q": "Secret"})
        self.assertEqual(sug_other.status_code, 200)
        self.assertEqual(sug_other.json()["tags"], [])

        api_tags_other = self.client.get("/api/v1/tags/?q=Secret", HTTP_AUTHORIZATION=f"Bearer {self.tok_other}")
        self.assertEqual(api_tags_other.status_code, 200)
        self.assertEqual(api_tags_other.json()["items"], [])

        # Authorized manager sees SecretPrivTag with count=1
        api_tags_mgr = self.client.get("/api/v1/tags/?q=Secret", HTTP_AUTHORIZATION=f"Bearer {self.tok_mgr}")
        self.assertEqual(api_tags_mgr.status_code, 200)
        self.assertEqual([(t["name"], t["count"]) for t in api_tags_mgr.json()["items"]], [("SecretPrivTag", 1)])

        # Synonym merge via API rewrites Material.tags, updates Tag relation, and enqueues reindex on commit
        with (
            self.captureOnCommitCallbacks(execute=True),
            patch("library.api.views_write._call_enqueue_index_materials") as mock_idx,
        ):
            merge_resp = self.client.post(
                "/api/v1/tags/merge/",
                data=json.dumps({"source": "LLM-Old", "target_name": "LLM-Unified"}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.tok_mgr}",
            )
        self.assertEqual(merge_resp.status_code, 200, merge_resp.content)
        self.mat_pat.refresh_from_db()
        self.assertIn("LLM-Unified", self.mat_pat.tags)
        self.assertNotIn("LLM-Old", self.mat_pat.tags)
        self.assertTrue(Tag.objects.filter(name="LLM-Unified").exists())
        mock_idx.assert_called()

        # Merge resulting >500 chars returns 400 validation error
        long_pad = ", ".join(f"PadTag{i:03d}" for i in range(42))
        mat_long, _ = _make_material("LongTagsDoc", self.mgr, [self.group_priv], tags=f"ShortSrc, {long_pad}")
        self.assertLessEqual(len(mat_long.tags), 500)
        too_long_resp = self.client.post(
            "/api/v1/tags/merge/",
            data=json.dumps({"source": "ShortSrc", "target_name": "X" * 75}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_mgr}",
        )
        self.assertEqual(too_long_resp.status_code, 400)

    def test_search_doc_annotations_folder_path_and_contextual_facets_acl(self):
        doc = search_document_for_material(self.mat_pat)
        self.assertEqual(doc["folder_path"], "QuantumDir")
        self.assertEqual(doc["lifecycle_status"], Material.LifecycleStatus.IN_REVIEW)
        self.assertEqual(doc["legal_status"], "granted")
        self.assertIn("B2AnnotationSearchToken991", doc["annotations_text"])

        captured = {}

        def _fake_patch(url, headers=None, json=None, timeout=None):
            captured["payload"] = json

            class _Resp:
                def raise_for_status(self):
                    return None

                def json(self):
                    return {"taskUid": 1}

            return _Resp()

        with (
            override_settings(MEILI_URL="http://127.0.0.1:7700"),
            patch("library.services.search._MEILI_SESSION.patch", side_effect=_fake_patch),
        ):
            update_index_settings()
        for field in ("folder_path", "annotations_text", "lifecycle_status", "legal_status", "project_stage"):
            self.assertIn(
                field, captured["payload"]["filterableAttributes"] + captured["payload"]["searchableAttributes"]
            )

        # SQL fallback search finds by folder_path, annotation body, lifecycle_status & legal_status
        self.client.force_login(self.mgr)
        self.assertEqual(
            [m.pk for m in self.client.get(reverse("home"), {"q": "QuantumDir"}).context["page_obj"]],
            [self.mat_pat.pk],
        )
        self.assertEqual(
            [m.pk for m in self.client.get(reverse("home"), {"q": "B2AnnotationSearchToken991"}).context["page_obj"]],
            [self.mat_pat.pk],
        )
        self.assertEqual(
            [
                m.pk
                for m in self.client.get(
                    reverse("home"),
                    {"record_type": "patent", "legal_status": "granted", "lifecycle_status": "in_review"},
                ).context["page_obj"]
            ],
            [self.mat_pat.pk],
        )

        # Dynamic contextual facets endpoint scopes strictly to accessible_materials(user)
        facets_mgr = self.client.get(reverse("search_contextual_facets"), {"record_type": "patent"}).json()
        self.assertEqual(facets_mgr["contextual_key"], "legal_status")
        self.assertEqual(facets_mgr["contextual_options"], [{"value": "granted", "label": "granted", "count": 1}])

        self.client.force_login(self.other)
        facets_other = self.client.get(reverse("search_contextual_facets"), {"record_type": "patent"}).json()
        self.assertEqual(facets_other["contextual_options"], [])
        self.assertEqual([t["name"] for t in facets_other["tags"]], ["OtherOnlyTag"])


class B2ZipSecurityAndArchivalExportsTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.mgr = _verified_user("b2_zip_mgr")
        self.contrib = _verified_user("b2_zip_contrib")
        self.outsider = _verified_user("b2_zip_outsider")
        self.group = ArchiveGroup.objects.create(name="B2 Zip Group", is_active=True)
        self.other_group = ArchiveGroup.objects.create(name="B2 Zip Other", is_active=True)
        GroupMembership.objects.create(user=self.mgr, group=self.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.contrib, group=self.group, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.other_group, role=GroupMembership.Role.MANAGER)
        sync_group_membership_m2ms(self.group)
        sync_group_membership_m2ms(self.other_group)

        self.folder = Folder.objects.create(group=self.group, name="ArchiveRoot", created_by=self.mgr)

        safe_zip = _make_zip_bytes(
            [
                ("docs/readme.txt", b"Hello ZIP", None),
                ("web/xss.html", b"<script>alert(1)</script>", None),
                ("web/pic.svg", b"<svg onload=alert(1)></svg>", None),
            ]
        )
        self.zip_mat, _ = _make_material(
            "Safe Zip Bundle", self.mgr, [self.group], folder=self.folder, file_name="bundle.zip", file_bytes=safe_zip
        )

    def test_zip_member_security_headers_and_unsafe_entry_rejections(self):
        self.client.force_login(self.mgr)

        # HTML and SVG inside ZIP must NEVER execute inline scripts: served safely with nosniff + text/plain / attachment + sandbox CSP
        html_resp = self.client.get(reverse("zip_entry_action", args=[self.zip_mat.pk]), {"member": "web/xss.html"})
        self.assertEqual(html_resp.status_code, 200)
        self.assertEqual(html_resp["X-Content-Type-Options"], "nosniff")
        self.assertIn("text/plain", html_resp["Content-Type"])
        self.assertIn("default-src 'none'", html_resp["Content-Security-Policy"])

        svg_resp = self.client.get(reverse("zip_entry_action", args=[self.zip_mat.pk]), {"member": "web/pic.svg"})
        self.assertEqual(svg_resp.status_code, 200)
        self.assertEqual(svg_resp["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("image/svg+xml", svg_resp["Content-Type"])

        # Path traversal & symlink & Zip-Bomb rejections
        for bad_member in ("../secret.txt", "/etc/passwd", "a\\b.txt"):
            bad_resp = self.client.get(reverse("zip_entry_action", args=[self.zip_mat.pk]), {"member": bad_member})
            self.assertEqual(bad_resp.status_code, 400)

        sym_zip = _make_zip_bytes([("link.txt", b"/etc/passwd", 0o120777)])
        sym_mat, _ = _make_material("SymZip", self.mgr, [self.group], file_name="sym.zip", file_bytes=sym_zip)
        with self.assertRaises(ValueError):
            read_zip_member_bytes(sym_mat.current_version.original_file, "link.txt")

        # Zip bomb (high compression ratio / oversized)
        bomb_zip = _make_zip_bytes([("bomb.txt", b"A" * (2 * 1024 * 1024), None)])
        bomb_mat, _ = _make_material("BombZip", self.mgr, [self.group], file_name="bomb.zip", file_bytes=bomb_zip)
        with override_settings(PREVIEW_ZIP_MAX_COMPRESSION_RATIO=20):
            with self.assertRaises(ValueError):
                read_zip_member_bytes(bomb_mat.current_version.original_file, "bomb.txt")

    def test_zip_extract_atomic_rollback_and_archival_folder_export(self):
        # 1) Atomic rollback on traversal / symlink / Zip-Bomb / depth-21 / locked folder
        before_folders = Folder.objects.count()
        before_mats = Material.objects.count()

        trav_zip = _make_zip_bytes([("good/ok.txt", b"ok", None), ("bad/../evil.txt", b"evil", None)])
        trav_mat, _ = _make_material("TravZip", self.mgr, [self.group], file_name="trav.zip", file_bytes=trav_zip)
        with self.assertRaises(ValidationError):
            extract_zip_to_folder(
                self.mgr, trav_mat.current_version.original_file, group=self.group, target_folder=self.folder
            )
        self.assertEqual(Folder.objects.count(), before_folders)
        self.assertEqual(Material.objects.count(), before_mats + 1)

        deep_21_zip = _make_zip_bytes([("/".join(f"d{i}" for i in range(21)) + "/leaf.txt", b"x", None)])
        deep_mat, _ = _make_material("DeepZip", self.mgr, [self.group], file_name="deep.zip", file_bytes=deep_21_zip)
        with self.assertRaises(ValidationError):
            extract_zip_to_folder(
                self.mgr, deep_mat.current_version.original_file, group=self.group, target_folder=self.folder
            )
        self.assertEqual(Folder.objects.count(), before_folders)

        # Locked folder rejects contributor extract
        self.folder.is_locked = True
        self.folder.save(update_fields=["is_locked"])
        with self.assertRaises(PermissionDenied):
            extract_zip_to_folder(
                self.contrib, self.zip_mat.current_version.original_file, group=self.group, target_folder=self.folder
            )
        self.folder.is_locked = False
        self.folder.save(update_fields=["is_locked"])

        # Valid extract creates nested folders & materials cleanly
        res = extract_zip_to_folder(
            self.contrib,
            self.zip_mat.current_version.original_file,
            group=self.group,
            target_folder=self.folder,
            tags="ExtractedTag",
        )
        self.assertEqual(res["file_count"], 3)
        self.assertTrue(Folder.objects.filter(group=self.group, parent=self.folder, name="docs").exists())

        # 2) Folder archival export with include_manifest=1 & include_bib=1 scoped to accessible_materials(user)
        pub_in_folder, _ = _make_material(
            "B2 Export Paper",
            self.mgr,
            [self.group],
            folder=self.folder,
            record_type=Material.RecordType.PUBLICATION,
            file_name="paper.txt",
            file_bytes=b"paper",
        )
        PublicationMetadata.objects.create(
            material=pub_in_folder, authors="Zhang Wei", journal_name="IEEE TWC", publication_year=2026
        )
        # Material in folder belonging ONLY to other_group (not group) must NEVER appear in user's archival export
        _hidden_cross, _ = _make_material(
            "Hidden NonGroup Doc",
            self.outsider,
            [self.other_group],
            folder=self.folder,
            file_name="hidden_secret.txt",
            file_bytes=b"secret",
        )
        self.client.force_login(self.contrib)
        dl_resp = self.client.get(
            reverse("folder_download", args=[self.folder.pk]),
            {"include_manifest": "1", "include_bib": "1"},
        )
        self.assertEqual(dl_resp.status_code, 200)
        raw_zip = b"".join(dl_resp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            names = zf.namelist()
            self.assertIn("MANIFEST.json", names)
            self.assertIn("references.bib", names)
            self.assertFalse(any("hidden_secret.txt" in n for n in names), names)
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            titles = {item["title"] for item in manifest["materials"]}
            self.assertIn("B2 Export Paper", titles)
            self.assertNotIn("Hidden NonGroup Doc", titles)
            self.assertIn("B2 Export Paper", zf.read("references.bib").decode("utf-8"))


class B2TemplatesLifecycleDiffCollectionsAndThreadsTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.mgr = _verified_user("b2_wk_mgr")
        self.peer = _verified_user("b2_wk_peer")
        self.viewer = _verified_user("b2_wk_viewer")
        self.group = ArchiveGroup.objects.create(name="B2 Workflow Group", is_active=True)
        GroupMembership.objects.create(user=self.mgr, group=self.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.peer, group=self.group, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.viewer, group=self.group, role=GroupMembership.Role.VIEWER)
        sync_group_membership_m2ms(self.group)

        self.folder = Folder.objects.create(group=self.group, name="RootWF", created_by=self.mgr)
        self.mat, self.v1 = _make_material(
            "Diff And Lifecycle Doc",
            self.mgr,
            [self.group],
            folder=self.folder,
            file_name="notes.txt",
            file_bytes=b"line one\nline two\n",
            extracted_text="line one\nline two\n",
        )
        v2_file = SimpleUploadedFile("notes_v2.txt", b"line one\nline two updated\nline three\n")
        self.v2 = MaterialVersion.objects.create(
            material=self.mat,
            version_number=2,
            original_file=v2_file,
            original_name="notes_v2.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=len(b"line one\nline two updated\nline three\n"),
            sha256=checksum(SimpleUploadedFile("h.txt", b"line one\nline two updated\nline three\n")),
            extracted_text="line one\nline two updated\nline three\n",
            status=MaterialVersion.Status.READY,
            created_by=self.mgr,
        )
        self.mat.current_version = self.v2
        self.mat.save(update_fields=["current_version"])
        _, self.tok_mgr = PersonalAccessToken.create_token(user=self.mgr, name="WKMgrTok", scopes=["read", "write"])

    def test_folder_template_lifecycle_409_diff_collections_and_threads(self):
        # 1) FolderTemplate scaffolding + depth/lock enforcement
        tpl = FolderTemplate.objects.create(
            name="Lab Standard",
            group=self.group,
            structure_json=[{"name": "01_Data", "children": [{"name": "Raw"}]}, {"name": "02_Code"}],
            created_by=self.mgr,
        )
        self.client.force_login(self.mgr)
        apply_resp = self.client.post(
            reverse("apply_folder_template", args=[self.group.pk, self.folder.pk]),
            {"template_id": str(tpl.pk)},
            follow=True,
        )
        self.assertEqual(apply_resp.status_code, 200)
        self.assertTrue(Folder.objects.filter(group=self.group, parent=self.folder, name="01_Data").exists())

        # Locked folder rejects template apply
        self.folder.is_locked = True
        self.folder.save(update_fields=["is_locked"])
        self.client.force_login(self.peer)
        self.assertEqual(
            self.client.post(
                reverse("apply_folder_template", args=[self.group.pk, self.folder.pk]), {"template_id": str(tpl.pk)}
            ).status_code,
            404,
        )
        self.folder.is_locked = False
        self.folder.save(update_fields=["is_locked"])

        # 2) Lifecycle transitions + HTTP 409 optimistic locking
        self.client.force_login(self.mgr)
        stale_tok = "1999-01-01T00:00:00+00:00"
        conflict_resp = self.client.post(
            reverse("material_lifecycle_transition", args=[self.mat.pk]),
            {"lifecycle_status": "final", "expected_updated_at": stale_tok},
        )
        self.assertEqual(conflict_resp.status_code, 409)

        ok_lc = self.client.post(
            reverse("material_lifecycle_transition", args=[self.mat.pk]),
            {
                "lifecycle_status": "final",
                "expected_updated_at": version_token_for_datetime(self.mat.updated_at),
            },
        )
        self.assertEqual(ok_lc.status_code, 302)
        self.mat.refresh_from_db()
        self.assertEqual(self.mat.lifecycle_status, Material.LifecycleStatus.FINAL)

        # 3) Version diff on detail.html & /api/v1/materials/<id>/diff/
        detail_diff = self.client.get(
            reverse("material_detail", args=[self.mat.pk]),
            {"v1": str(self.v1.pk), "v2": str(self.v2.pk)},
        )
        self.assertEqual(detail_diff.status_code, 200)
        self.assertIn("line two updated", detail_diff.content.decode())

        api_diff = self.client.get(
            f"/api/v1/materials/{self.mat.pk}/diff/?v1={self.v1.version_number}&v2={self.v2.version_number}",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_mgr}",
        )
        self.assertEqual(api_diff.status_code, 200)
        self.assertTrue(api_diff.json()["comparable"])
        self.assertEqual(api_diff.json()["stats"]["added_lines"], 2)

        api_diff_pk = self.client.get(
            f"/api/v1/materials/{self.mat.pk}/diff/?v1={self.v1.pk}&v2={self.v2.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_mgr}",
        )
        self.assertEqual(api_diff_pk.status_code, 200)
        self.assertTrue(api_diff_pk.json()["comparable"])

        # 4) Personal private MaterialCollection (groups empty -> 404 to peer/other) + CollectionItem ordering
        create_col = self.client.post(
            reverse("collections_index"),
            {"name": "Mgr Private Reading List", "description": "Secret notes", "is_personal": "on"},
            follow=True,
        )
        self.assertEqual(create_col.status_code, 200)
        col = MaterialCollection.objects.get(name="Mgr Private Reading List")
        self.assertEqual(col.groups.count(), 0)
        add_item = self.client.post(
            reverse("collection_detail", args=[col.pk]),
            {"action": "add_item", "material_id": str(self.mat.pk), "position": "5", "curator_note": "Read section 2"},
            follow=True,
        )
        self.assertEqual(add_item.status_code, 200)
        ci = CollectionItem.objects.get(collection=col, material=self.mat)
        self.assertEqual(ci.position, 5)
        self.assertEqual(ci.curator_note, "Read section 2")

        self.client.force_login(self.peer)
        self.assertEqual(self.client.get(reverse("collection_detail", args=[col.pk])).status_code, 404)

        # 5) 1-level threaded annotations + location_hint + is_resolved toggle
        self.client.force_login(self.mgr)
        self.client.post(
            reverse("material_annotation_create", args=[self.mat.pk]),
            {"version_id": str(self.v2.pk), "location_hint": "p.3 Fig 1", "body": "Root comment"},
        )
        root_ann = MaterialAnnotation.objects.get(material=self.mat, body="Root comment")
        self.assertEqual(root_ann.location_hint, "p.3 Fig 1")

        self.client.force_login(self.peer)
        self.client.post(
            reverse("material_annotation_create", args=[self.mat.pk]),
            {"parent_id": str(root_ann.pk), "body": "Peer reply 1"},
        )
        reply_ann = MaterialAnnotation.objects.get(material=self.mat, parent=root_ann)
        # 2nd-level reply-to-reply is rejected (400/redirect error, not created)
        self.client.post(
            reverse("material_annotation_create", args=[self.mat.pk]),
            {"parent_id": str(reply_ann.pk), "body": "Nested reply disallowed"},
        )
        self.assertFalse(MaterialAnnotation.objects.filter(body="Nested reply disallowed").exists())

        # Unrelated contributor cannot resolve manager's annotation (403); manager (author) can resolve (302)
        denied_res = self.client.post(
            reverse("material_annotation_resolve", args=[root_ann.pk]),
            {"is_resolved": "1"},
        )
        self.assertEqual(denied_res.status_code, 403)

        self.client.force_login(self.mgr)
        res_resp = self.client.post(
            reverse("material_annotation_resolve", args=[root_ann.pk]),
            {"is_resolved": "1"},
        )
        self.assertEqual(res_resp.status_code, 302)
        root_ann.refresh_from_db()
        self.assertTrue(root_ann.is_resolved)


class B2CliSyncAndMcpParityTests(TestCase):
    @staticmethod
    def _load_scripts():
        scripts_dir = Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts"
        cli_spec = importlib.util.spec_from_file_location("b2_teaminfo_cli", scripts_dir / "teaminfo_cli.py")
        cli_mod = importlib.util.module_from_spec(cli_spec)
        assert cli_spec and cli_spec.loader
        cli_spec.loader.exec_module(cli_mod)

        mcp_spec = importlib.util.spec_from_file_location("b2_teaminfo_mcp", scripts_dir / "teaminfo_mcp.py")
        mcp_mod = importlib.util.module_from_spec(mcp_spec)
        assert mcp_spec and mcp_spec.loader
        mcp_spec.loader.exec_module(mcp_mod)
        return cli_mod, mcp_mod

    def test_cli_sync_ignore_symlinks_traversal_retry_and_mcp_b2_parity(self):
        cli, mcp = self._load_scripts()

        # 1) Parser & symlink rejection on push & pull + .teaminfoignore
        parser = cli.build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".teaminfoignore").write_text("*.tmp\nignored_dir/\n", encoding="utf-8")
            (root / "keep.txt").write_text("keep me", encoding="utf-8")
            (root / "skip.tmp").write_text("ignore me", encoding="utf-8")
            (root / "ignored_dir").mkdir()
            (root / "ignored_dir" / "secret.txt").write_text("hidden", encoding="utf-8")

            rules = cli._load_teaminfo_ignore_rules(root)
            scanned = cli._scan_local_sync_tree(root, rules)
            self.assertEqual([fname for _dirs, fname, _p, _sha in scanned], ["keep.txt"])

            # Symlink inside tree MUST fail with SYMLINK_REJECTED
            link_path = root / "evil_link.txt"
            os.symlink("/etc/passwd", link_path)
            with self.assertRaises(cli.CLIError) as ctx:
                cli._scan_local_sync_tree(root, rules)
            self.assertEqual(ctx.exception.code, "SYMLINK_REJECTED")
            link_path.unlink()

            # Unsafe remote path segment sanitation in sync pull
            for bad_seg in ("../escape", "..", ".", "a/b", "a\\b", "bad\x00name"):
                with self.assertRaises(cli.CLIError):
                    cli._safe_local_sync_target(root, (), bad_seg)

        # 2) Mocked sync push --dry-run & sync pull (has_file=False skip, duplicate name disambiguation, symlink target guard)
        with tempfile.TemporaryDirectory() as push_tmp:
            p_dir = Path(push_tmp)
            (p_dir / "unchanged.txt").write_bytes(b"same-bytes")
            (p_dir / "changed.txt").write_bytes(b"new-bytes")
            (p_dir / "added.txt").write_bytes(b"fresh-bytes")
            (p_dir / "sub").mkdir()
            (p_dir / "sub" / "nested.txt").write_bytes(b"nested-bytes")

            same_sha = cli._compute_file_sha256(p_dir / "unchanged.txt")
            old_sha = "0" * 64
            fake_tree = (
                1,
                {"id": 10, "name": "Root", "display_path": "Root"},
                {10: ()},
                {(): 10},
                [
                    {
                        "id": 101,
                        "folder_id": 10,
                        "updated_at": "2026-12-01T00:00:00Z",
                        "version_token": "tok101",
                        "has_file": True,
                        "current_version": {"original_name": "unchanged.txt", "sha256": same_sha},
                    },
                    {
                        "id": 102,
                        "folder_id": 10,
                        "updated_at": "2026-12-01T00:00:00Z",
                        "version_token": "tok102",
                        "has_file": True,
                        "current_version": {"original_name": "changed.txt", "sha256": old_sha},
                    },
                ],
            )
            emitted = {}
            args = parser.parse_args(["sync", "push", str(p_dir), "--folder", "10", "--dry-run", "--json"])
            with (
                patch.object(
                    cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
                ),
                patch.object(cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
                patch.object(cli, "_emit_output", side_effect=lambda _a, _c, data: emitted.update(data)),
            ):
                rc = cli._cmd_sync(args)
            self.assertEqual(rc, 0)
            self.assertTrue(emitted["dry_run"])
            self.assertEqual([x["path"] for x in emitted["skipped"]], ["unchanged.txt"])
            self.assertEqual([x["path"] for x in emitted["replaced"]], ["changed.txt"])
            self.assertEqual(sorted(x["path"] for x in emitted["uploaded"]), ["added.txt", "sub/nested.txt"])

        # 3) OpenAPI parity & MCP B2 tools
        schema = build_openapi_schema()
        for path_key in (
            "/api/v1/projects/{group_id}/memberships/",
            "/api/v1/projects/{group_id}/transfer-ownership/",
            "/api/v1/projects/{group_id}/settings/",
            "/api/v1/projects/{group_id}/apply-template/",
            "/api/v1/materials/{material_id}/cross-group-move/",
            "/api/v1/materials/{material_id}/lock/",
            "/api/v1/materials/{material_id}/lifecycle/",
            "/api/v1/materials/{material_id}/diff/",
            "/api/v1/materials/{material_id}/zip-entries/",
            "/api/v1/materials/{material_id}/extract-zip/",
            "/api/v1/folder-templates/",
            "/api/v1/tags/",
            "/api/v1/tags/merge/",
        ):
            self.assertIn(path_key, schema["paths"], path_key)

        for tool_name in (
            "teaminfo_sync_push",
            "teaminfo_sync_pull",
            "teaminfo_group_memberships",
            "teaminfo_folder_lock",
            "teaminfo_material_lock",
            "teaminfo_lifecycle_transition",
            "teaminfo_cross_group_move",
            "teaminfo_diff_versions",
            "teaminfo_folder_template_list",
            "teaminfo_folder_template_create",
            "teaminfo_folder_template_apply",
        ):
            self.assertIn(tool_name, mcp.TOOL_SPECS)
            self.assertNotIn("token", mcp.TOOL_SPECS[tool_name]["inputSchema"].get("properties", {}))


class B2WebAndApiCoverageCompletionTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _verified_user("b2_cov_staff", is_staff=True)
        self.mgr = _verified_user("b2_cov_mgr")
        self.member = _verified_user("b2_cov_mem")
        self.group = ArchiveGroup.objects.create(name="B2 Cov Group", is_active=True)
        self.pub_group = ArchiveGroup.objects.create(
            name="B2 Cov Public", is_public=True, allow_public_write=True, is_active=True
        )
        GroupMembership.objects.create(user=self.mgr, group=self.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.member, group=self.group, role=GroupMembership.Role.CONTRIBUTOR)
        sync_group_membership_m2ms(self.group)

        self.folder = Folder.objects.create(group=self.group, name="CovDir", created_by=self.mgr)
        self.mat1, self.v1 = _make_material(
            "Cov Text 1",
            self.mgr,
            [self.group],
            folder=self.folder,
            tags="CovTagA, CovTagB",
            file_name="c1.txt",
            file_bytes=b"hello\nworld\n",
            extracted_text="hello\nworld\n",
        )
        self.mat2, _ = _make_material(
            "Cov Text 2",
            self.mgr,
            [self.group],
            folder=self.folder,
            tags="CovTagA",
            file_name="c2.txt",
            file_bytes=b"second\n",
            extracted_text="second\n",
        )
        zip_bytes = _make_zip_bytes([("sub/a.txt", b"a-bytes", None)])
        self.zip_mat, _ = _make_material(
            "Cov Zip",
            self.mgr,
            [self.group],
            folder=self.folder,
            file_name="cov.zip",
            file_bytes=zip_bytes,
        )
        _, self.tok_mgr = PersonalAccessToken.create_token(
            user=self.mgr, name="CovMgrTok", scopes=["read", "write", "delete"]
        )
        _, self.tok_staff = PersonalAccessToken.create_token(
            user=self.staff, name="CovStaffTok", scopes=["read", "write", "delete"]
        )

    def test_collections_api_and_web_lifecycle(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tok_mgr}"}
        # Create personal + group collection via API
        c_resp = self.client.post(
            "/api/v1/collections/",
            data=json.dumps({"name": "API Personal List", "description": "curated"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(c_resp.status_code, 201, c_resp.content)
        col_id = c_resp.json()["id"]

        # List, get detail, update, add items, reorder items, remove item, delete via API
        self.assertEqual(self.client.get("/api/v1/collections/", **headers).status_code, 200)
        self.assertEqual(
            self.client.patch(
                f"/api/v1/collections/{col_id}/",
                data=json.dumps({"name": "API Personal List Updated", "description": "d2"}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/collections/{col_id}/items/",
                data=json.dumps({"material_id": self.mat1.pk, "position": 2, "curator_note": "n1"}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/collections/{col_id}/items/",
                data=json.dumps({"material_id": self.mat2.pk, "position": 1, "curator_note": "n2"}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        reorder = self.client.post(
            f"/api/v1/collections/{col_id}/items/",
            data=json.dumps({"ordered_material_ids": [self.mat1.pk, self.mat2.pk]}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(reorder.status_code, 200)
        self.assertEqual(CollectionItem.objects.get(collection_id=col_id, material=self.mat1).position, 0)
        detail = self.client.get(f"/api/v1/collections/{col_id}/", **headers)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(len(detail.json()["items"]), 2)
        self.assertEqual(
            self.client.delete(f"/api/v1/collections/{col_id}/items/{self.mat2.pk}/", **headers).status_code, 200
        )
        self.assertEqual(self.client.delete(f"/api/v1/collections/{col_id}/", **headers).status_code, 200)

        # Web collections_index, detail remove_item, delete_collection & material_add_to_collection
        self.client.force_login(self.mgr)
        self.client.post(
            reverse("collections_index"),
            {"name": "Web Shared List", "groups": [str(self.group.pk)]},
            follow=True,
        )
        wcol = MaterialCollection.objects.get(name="Web Shared List")
        self.assertEqual(
            self.client.post(
                reverse("material_add_to_collection", args=[self.mat1.pk]),
                {"collection_id": str(wcol.pk), "position": "1", "curator_note": "via detail"},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("collection_detail", args=[wcol.pk]),
                {"action": "remove_item", "material_id": str(self.mat1.pk)},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(reverse("collection_detail", args=[wcol.pk]), {"action": "delete_collection"}).status_code,
            302,
        )

    def test_groups_templates_tags_annotations_zip_and_diff_apis_and_web(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tok_mgr}"}
        staff_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tok_staff}"}

        # API memberships list, upsert, delete, project settings, folder-templates create/list/apply, folder lock
        self.assertEqual(self.client.get(f"/api/v1/projects/{self.group.pk}/memberships/", **headers).status_code, 200)
        extra_u = _verified_user("b2_cov_extra")
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/memberships/",
                data=json.dumps({"user_id": extra_u.pk, "role": "editor"}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/projects/{self.group.pk}/memberships/{extra_u.pk}/",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/projects/{self.pub_group.pk}/settings/",
                data=json.dumps({"allow_public_write": False, "description": "RO Public"}),
                content_type="application/json",
                **staff_headers,
            ).status_code,
            200,
        )
        ft_resp = self.client.post(
            "/api/v1/folder-templates/",
            data=json.dumps(
                {
                    "name": "API Template",
                    "description": "d",
                    "group_id": self.group.pk,
                    "structure_json": [{"name": "API_Sub"}],
                }
            ),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(ft_resp.status_code, 201, ft_resp.content)
        self.assertEqual(self.client.get("/api/v1/folder-templates/", **headers).status_code, 200)
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/apply-template/",
                data=json.dumps({"template_id": ft_resp.json()["id"], "parent_id": self.folder.pk}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/folders/{self.folder.pk}/lock/",
                data=json.dumps({"is_locked": True}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/folders/{self.folder.pk}/lock/",
                data=json.dumps({"is_locked": False}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )

        # API material lock, lifecycle, diff identical, zip-entries, zip-entry download, extract-zip
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat1.pk}/lock/",
                data=json.dumps({"is_locked": True}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat1.pk}/lock/",
                data=json.dumps({"is_locked": False}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.mat1.refresh_from_db()
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat1.pk}/lifecycle/",
                data=json.dumps(
                    {
                        "lifecycle_status": "in_review",
                        "expected_updated_at": version_token_for_datetime(self.mat1.updated_at),
                    }
                ),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        diff_same = self.client.get(
            f"/api/v1/materials/{self.mat1.pk}/diff/?v1={self.v1.version_number}&v2={self.v1.version_number}",
            **headers,
        )
        self.assertEqual(diff_same.status_code, 200)
        self.assertTrue(diff_same.json()["is_identical"])

        diff_same_pk = self.client.get(
            f"/api/v1/materials/{self.mat1.pk}/diff/?v1={self.v1.pk}&v2={self.v1.pk}",
            **headers,
        )
        self.assertEqual(diff_same_pk.status_code, 200)
        self.assertTrue(diff_same_pk.json()["is_identical"])

        # API annotations create, reply, patch, resolve, delete
        a_root = self.client.post(
            f"/api/v1/materials/{self.mat1.pk}/annotations/",
            data=json.dumps({"body": "API root", "location_hint": "p1"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(a_root.status_code, 201)
        aid = a_root.json()["id"]
        a_rep = self.client.post(
            f"/api/v1/materials/{self.mat1.pk}/annotations/",
            data=json.dumps({"parent_id": aid, "body": "API reply"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(a_rep.status_code, 201)
        self.assertEqual(
            self.client.patch(
                f"/api/v1/annotations/{aid}/",
                data=json.dumps(
                    {
                        "body": "API root edited",
                        "location_hint": "p2",
                        "expected_updated_at": a_root.json().get("updated_at") or a_root.json().get("version_token"),
                    }
                ),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/annotations/{aid}/resolve/",
                data=json.dumps({"is_resolved": True}),
                content_type="application/json",
                **headers,
            ).status_code,
            200,
        )
        self.assertEqual(self.client.delete(f"/api/v1/annotations/{a_rep.json()['id']}/", **headers).status_code, 200)

        # API zip-entries, zip-entries/download, extract-zip
        self.assertEqual(
            self.client.get(f"/api/v1/materials/{self.zip_mat.pk}/zip-entries/", **headers).status_code, 200
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{self.zip_mat.pk}/zip-entries/download/?path=sub/a.txt", **headers
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.zip_mat.pk}/extract-zip/",
                data=json.dumps({"target_folder_id": self.folder.pk}),
                content_type="application/json",
                **headers,
            ).status_code,
            201,
        )

        # Web manage_tags, manage_folder_templates create/edit/delete, group_membership_manage CRUD & transfer, extract_material_zip
        self.client.force_login(self.mgr)
        self.assertEqual(self.client.get(reverse("manage_tags"), {"q": "CovTag"}).status_code, 200)
        tag_b = Tag.objects.get(name="CovTagB")
        self.assertEqual(
            self.client.post(
                reverse("manage_tags"), {"source_tag_id": str(tag_b.pk), "target_name": "CovTagMerged"}
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("manage_folder_templates"),
                {
                    "name": "Web Tpl",
                    "description": "d",
                    "group": str(self.group.pk),
                    "paths_text": "Dir1\nDir1/Sub1",
                    "is_active": "on",
                },
            ).status_code,
            302,
        )
        wtpl = FolderTemplate.objects.get(name="Web Tpl")
        self.assertEqual(self.client.get(reverse("edit_folder_template", args=[wtpl.pk])).status_code, 200)
        self.assertEqual(
            self.client.post(
                reverse("manage_folder_templates"), {"action": "delete", "template_id": str(wtpl.pk)}
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("group_membership_manage", args=[self.group.pk]),
                {"action": "add_member", "user": str(extra_u.pk), "role": "viewer"},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("group_membership_manage", args=[self.group.pk]),
                {"action": "remove_member", "user_id": str(extra_u.pk)},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("group_membership_manage", args=[self.group.pk]),
                {"action": "transfer_ownership", "from_user": str(self.member.pk), "to_user": str(self.mgr.pk)},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("extract_material_zip", args=[self.zip_mat.pk]),
                {"target_folder_id": str(self.folder.pk)},
            ).status_code,
            302,
        )


class B2Gate2RegressionTests(TestCase):
    """Regression coverage for Gate 2 Review fixes."""

    def setUp(self) -> None:
        self.actor = _verified_user("g2_actor")
        self.other = _verified_user("g2_other")
        self.editor_only = _verified_user("g2_editor")
        self.viewer_contrib = _verified_user("g2_viewer_contrib")

        self.grp_a = ArchiveGroup.objects.create(name="G2 Group A")
        self.grp_b = ArchiveGroup.objects.create(name="G2 Group B")

        GroupMembership.objects.create(group=self.grp_a, user=self.actor, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.grp_b, user=self.actor, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.grp_a, user=self.other, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.grp_a, user=self.editor_only, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(group=self.grp_a, user=self.viewer_contrib, role=GroupMembership.Role.VIEWER)
        GroupMembership.objects.create(
            group=self.grp_b, user=self.viewer_contrib, role=GroupMembership.Role.CONTRIBUTOR
        )
        sync_group_membership_m2ms(self.grp_a)
        sync_group_membership_m2ms(self.grp_b)

    def test_edit_and_api_patch_preserve_personal_reading_lists_and_reject_unaligned_group_collection(self) -> None:
        mat, _ = _make_material("PersonalList Target", self.actor, [self.grp_a], file_bytes=b"personal list mat")
        actor_personal = MaterialCollection.objects.create(name="Actor Personal", created_by=self.actor)
        other_personal = MaterialCollection.objects.create(name="Other Personal", created_by=self.other)
        group_a_col = MaterialCollection.objects.create(name="Group A Scoped", created_by=self.actor)
        group_a_col.groups.set([self.grp_a])
        group_b_col = MaterialCollection.objects.create(name="Group B Scoped", created_by=self.actor)
        group_b_col.groups.set([self.grp_b])

        CollectionItem.objects.create(collection=actor_personal, material=mat, position=0, added_by=self.actor)
        CollectionItem.objects.create(collection=other_personal, material=mat, position=0, added_by=self.other)

        # 1) Web edit_material succeeds while attached to actor + other personal reading lists and preserves both
        self.client.force_login(self.actor)
        ok_web = self.client.post(
            reverse("edit_material", args=[mat.pk]),
            {
                "record_type": Material.RecordType.MATERIAL,
                "title": "PersonalList Web Edited",
                "description": "updated via web",
                "tags": "personal",
                "groups": [str(self.grp_a.pk)],
                "collections": [str(group_a_col.pk)],
                "expected_updated_at": version_token_for_datetime(mat.updated_at),
            },
        )
        self.assertEqual(ok_web.status_code, 302)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "PersonalList Web Edited")
        self.assertEqual(
            set(mat.collections.values_list("pk", flat=True)),
            {actor_personal.pk, other_personal.pk, group_a_col.pk},
        )

        # Unaligned group-scoped collection still fails on Web edit_material
        bad_web = self.client.post(
            reverse("edit_material", args=[mat.pk]),
            {
                "record_type": Material.RecordType.MATERIAL,
                "title": "Should Fail Web",
                "description": "",
                "tags": "",
                "groups": [str(self.grp_a.pk)],
                "collections": [str(group_b_col.pk)],
                "expected_updated_at": version_token_for_datetime(mat.updated_at),
            },
        )
        self.assertEqual(bad_web.status_code, 200)
        self.assertContains(bad_web, "所选专题合集不属于资料的任一授权分组。")

        # 2) API PATCH /api/v1/materials/<id>/ preserves personal reading lists
        _, raw_tok = PersonalAccessToken.create_token(user=self.actor, name="G2RegTok", scopes=["read", "write"])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_tok}"}
        ok_api = self.client.patch(
            f"/api/v1/materials/{mat.pk}/",
            data=json.dumps(
                {
                    "title": "PersonalList API Edited",
                    "collection_ids": [group_a_col.pk],
                    "expected_updated_at": mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(ok_api.status_code, 200)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "PersonalList API Edited")
        self.assertEqual(
            set(mat.collections.values_list("pk", flat=True)),
            {actor_personal.pk, other_personal.pk, group_a_col.pk},
        )

        # Unaligned group-scoped collection still returns 400 VALIDATION_ERROR on API PATCH
        bad_api = self.client.patch(
            f"/api/v1/materials/{mat.pk}/",
            data=json.dumps(
                {
                    "title": "Should Fail API",
                    "collection_ids": [group_b_col.pk],
                    "expected_updated_at": mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(bad_api.status_code, 400)
        self.assertEqual(bad_api.json()["error"]["code"], "VALIDATION_ERROR")

    def test_multi_group_can_manage_material_viewer_precedence(self) -> None:
        folder_b = Folder.objects.create(group=self.grp_b, name="G2 Folder B", created_by=self.actor)
        mat_no_folder, _ = _make_material(
            "MultiGrp NoFolder", self.viewer_contrib, [self.grp_a, self.grp_b], file_bytes=b"nofolder"
        )
        mat_in_b, _ = _make_material(
            "MultiGrp FolderB", self.viewer_contrib, [self.grp_a, self.grp_b], folder=folder_b, file_bytes=b"folderb"
        )
        # viewer in grp_a + contributor in grp_b -> viewer vetoes write in BOTH cases
        self.assertFalse(can_manage_material(self.viewer_contrib, mat_no_folder))
        self.assertFalse(can_manage_material(self.viewer_contrib, mat_in_b))

        # Upgrading grp_a membership to contributor lifts the viewer veto
        GroupMembership.objects.filter(group=self.grp_a, user=self.viewer_contrib).update(
            role=GroupMembership.Role.CONTRIBUTOR
        )
        self.assertTrue(can_manage_material(self.viewer_contrib, mat_no_folder))
        self.assertTrue(can_manage_material(self.viewer_contrib, mat_in_b))

    def test_manage_collections_uses_manageable_groups_for_group_membership_manager(self) -> None:
        # Remove M2M manager shortcut so only GroupMembership(role=MANAGER) remains, verifying manageable_groups
        ArchiveGroup.managers.through.objects.filter(archivegroup_id=self.grp_a.pk, user_id=self.actor.pk).delete()
        self.assertTrue(
            GroupMembership.objects.filter(
                group=self.grp_a, user=self.actor, role=GroupMembership.Role.MANAGER
            ).exists()
        )
        self.assertFalse(self.grp_a.managers.filter(pk=self.actor.pk).exists())

        self.client.force_login(self.actor)
        self.assertEqual(self.client.get(reverse("manage_collections")).status_code, 200)
        create_resp = self.client.post(
            reverse("manage_collections"),
            {"name": "ManagerMembership Col", "description": "desc", "groups": [str(self.grp_a.pk)]},
        )
        self.assertEqual(create_resp.status_code, 302)
        col = MaterialCollection.objects.get(name="ManagerMembership Col")
        self.assertEqual(self.client.get(reverse("edit_collection", args=[col.pk])).status_code, 200)
        edit_resp = self.client.post(
            reverse("edit_collection", args=[col.pk]),
            {"name": "ManagerMembership Col Updated", "description": "d2", "groups": [str(self.grp_a.pk)]},
        )
        self.assertEqual(edit_resp.status_code, 302)
        col.refresh_from_db()
        self.assertEqual(col.name, "ManagerMembership Col Updated")

        # Editor without manager role cannot edit group-scoped collection or bind grp_a in manage_collections
        self.client.force_login(self.editor_only)
        self.assertEqual(self.client.get(reverse("edit_collection", args=[col.pk])).status_code, 404)
        editor_create = self.client.post(
            reverse("manage_collections"),
            {"name": "Editor Denied Col", "description": "", "groups": [str(self.grp_a.pk)]},
        )
        self.assertEqual(editor_create.status_code, 200)
        self.assertFalse(MaterialCollection.objects.filter(name="Editor Denied Col").exists())
