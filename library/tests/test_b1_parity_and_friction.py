import io
import json
from pathlib import Path
import re
import tempfile
from unittest.mock import patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from library.api.openapi import build_openapi_schema
from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    StarredMaterial,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from library.services.audit import get_material_audit_history, scrub_audit_details_for_display
from library.services.folders import (
    MAX_FOLDER_DEPTH,
    MAX_FOLDER_PATH_LENGTH,
    annotate_folder_material_counts,
)
from library.services.material_ops import version_token_for_datetime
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
    document_date=None,
    file_name: str | None = "doc.txt",
    file_bytes: bytes = b"sample-content",
    status: str = MaterialVersion.Status.READY,
    deleted: bool = False,
):
    mat = Material.objects.create(
        title=title,
        uploaded_by=uploaded_by,
        folder=folder,
        tags=tags,
        record_type=record_type,
        document_date=document_date,
        deleted_at=timezone.now() if deleted else None,
        deleted_by=uploaded_by if deleted else None,
    )
    mat.groups.set(groups)
    ver = None
    if file_name is not None:
        uploaded = SimpleUploadedFile(file_name, file_bytes, content_type="text/plain")
        digest = checksum(uploaded)
        uploaded.seek(0)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=uploaded,
            original_name=file_name,
            extension=Path(file_name).suffix.lower(),
            content_type="text/plain",
            file_size=len(file_bytes),
            sha256=digest,
            status=status,
            created_by=uploaded_by,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
    return mat, ver


class B1UploadHashCheckAndDuplicateTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _verified_user("b1_up_staff", is_staff=True)
        self.owner = _verified_user("b1_up_owner")
        self.peer = _verified_user("b1_up_peer")
        self.outsider = _verified_user("b1_up_outsider")

        self.group_a = ArchiveGroup.objects.create(name="B1 Up Group A", is_active=True)
        self.group_a.members.add(self.owner, self.peer)
        self.group_b = ArchiveGroup.objects.create(name="B1 Up Group B", is_active=True)
        self.group_b.members.add(self.outsider)

        self.shared_bytes = b"shared-duplicate-payload-for-b1"
        self.shared_sha = checksum(SimpleUploadedFile("shared.txt", self.shared_bytes))
        self.hidden_bytes = b"hidden-group-b-only-payload"
        self.hidden_sha = checksum(SimpleUploadedFile("hidden.txt", self.hidden_bytes))

        self.mat_owner, _ = _make_material(
            "Owner Existing Doc",
            self.owner,
            [self.group_a],
            file_name="owner.txt",
            file_bytes=self.shared_bytes,
        )
        self.mat_hidden, _ = _make_material(
            "Hidden Group B Doc",
            self.outsider,
            [self.group_b],
            file_name="hidden.txt",
            file_bytes=self.hidden_bytes,
        )

    def test_upload_check_hash_acl_isolation_and_can_manage(self):
        # Unauthenticated redirects; GET returns 405
        self.assertEqual(
            self.client.post(reverse("upload_check_hash"), {"sha256": self.shared_sha}).status_code,
            302,
        )
        self.client.force_login(self.peer)
        self.assertEqual(self.client.get(reverse("upload_check_hash")).status_code, 405)

        # Peer in group_a sees mat_owner with can_manage=False, and ZERO matches for group_b's hidden hash
        resp = self.client.post(
            reverse("upload_check_hash"),
            data=json.dumps({"hashes": [self.shared_sha, self.hidden_sha]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["has_duplicates"])
        self.assertEqual(len(payload["matches"][self.shared_sha]), 1)
        hit = payload["matches"][self.shared_sha][0]
        self.assertEqual(hit["material_id"], self.mat_owner.pk)
        self.assertFalse(hit["can_manage"])
        self.assertEqual(payload["matches"][self.hidden_sha], [])

        # Owner sees can_manage=True on own material
        self.client.force_login(self.owner)
        owner_resp = self.client.post(
            reverse("upload_check_hash"),
            data=json.dumps({"sha256": self.shared_sha}),
            content_type="application/json",
        )
        self.assertEqual(owner_resp.status_code, 200)
        self.assertTrue(owner_resp.json()["matches"][self.shared_sha][0]["can_manage"])

    def test_nojs_duplicate_interstitial_three_choices_and_404_guard(self):
        # Peer uploads duplicate of owner's material without JS -> interstitial hides "new_version" option
        self.client.force_login(self.peer)
        interstitial_peer = self.client.post(
            reverse("upload"),
            {
                "record_type": "material",
                "title": "Peer Dup Attempt",
                "groups": [str(self.group_a.pk)],
                "files": SimpleUploadedFile("dup_peer.txt", self.shared_bytes, content_type="text/plain"),
            },
        )
        self.assertEqual(interstitial_peer.status_code, 200)
        html_peer = interstitial_peer.content.decode()
        self.assertIn('name="pending_upload_token"', html_peer)
        self.assertIn(reverse("material_detail", args=[self.mat_owner.pk]), html_peer)
        self.assertIn('value="separate"', html_peer)
        self.assertNotIn(f'value="new_version:{self.mat_owner.pk}"', html_peer)

        token_match = re.search(r'name="pending_upload_token" value="([^"]+)"', html_peer)
        self.assertIsNotNone(token_match)
        pending_token = token_match.group(1)

        # Tampered POST attempting new_version on unmanaged mat_owner MUST fail with 404
        forged_resp = self.client.post(
            reverse("upload"),
            {
                "pending_upload_token": pending_token,
                "file_0_duplicate_resolution": f"new_version:{self.mat_owner.pk}",
            },
        )
        self.assertEqual(forged_resp.status_code, 404)
        self.assertEqual(self.mat_owner.versions.count(), 1)

        # Direct POST bypassing interstitial with unauthorized new_version also returns 404
        forged_direct = self.client.post(
            reverse("upload"),
            {
                "record_type": "material",
                "title": "Direct Forged",
                "groups": [str(self.group_a.pk)],
                "file_0_duplicate_resolution": f"new_version:{self.mat_owner.pk}",
                "files": SimpleUploadedFile("forged.txt", self.shared_bytes, content_type="text/plain"),
            },
        )
        self.assertEqual(forged_direct.status_code, 404)

        # Choosing "separate" completes creation cleanly
        with patch("library.views._helpers._enqueue_processing"), patch("library.views.enqueue_index_versions"):
            sep_resp = self.client.post(
                reverse("upload"),
                {
                    "pending_upload_token": pending_token,
                    "file_0_duplicate_resolution": "separate",
                },
            )
        self.assertEqual(sep_resp.status_code, 302)
        self.assertTrue(Material.objects.filter(title="Peer Dup Attempt").exists())

        # Owner gets new_version:<id> option in interstitial and can upgrade to v2 with version notes
        self.client.force_login(self.owner)
        interstitial_owner = self.client.post(
            reverse("upload"),
            {
                "record_type": "material",
                "title": "Owner Upgrade",
                "change_note": "补充修订说明",
                "version_label": "R1返修",
                "groups": [str(self.group_a.pk)],
                "files": SimpleUploadedFile("owner_v2.txt", self.shared_bytes, content_type="text/plain"),
            },
        )
        self.assertEqual(interstitial_owner.status_code, 200)
        html_owner = interstitial_owner.content.decode()
        self.assertIn(f'value="new_version:{self.mat_owner.pk}"', html_owner)
        owner_token = re.search(r'name="pending_upload_token" value="([^"]+)"', html_owner).group(1)

        with patch("library.views._helpers._enqueue_processing"), patch("library.views.enqueue_index_versions"):
            upgrade_resp = self.client.post(
                reverse("upload"),
                {
                    "pending_upload_token": owner_token,
                    "file_0_duplicate_resolution": f"new_version:{self.mat_owner.pk}",
                },
            )
        self.assertRedirects(
            upgrade_resp,
            reverse("material_detail", args=[self.mat_owner.pk]),
            fetch_redirect_response=False,
        )
        self.mat_owner.refresh_from_db()
        self.assertEqual(self.mat_owner.versions.count(), 2)
        self.assertEqual(self.mat_owner.current_version.version_number, 2)
        self.assertEqual(self.mat_owner.current_version.change_note, "补充修订说明")
        self.assertEqual(self.mat_owner.current_version.version_label, "R1返修")


class B1BulkOrganizeAndFolderGuardrailTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _verified_user("b1_bulk_staff", is_staff=True)
        self.owner = _verified_user("b1_bulk_owner")
        self.group_priv = ArchiveGroup.objects.create(name="B1 Bulk Priv", is_active=True, is_public=False)
        self.group_priv.members.add(self.owner)
        self.group_priv.managers.add(self.owner)
        self.group_priv2 = ArchiveGroup.objects.create(name="B1 Bulk Priv 2", is_active=True, is_public=False)
        self.group_priv2.members.add(self.owner)
        self.group_pub = ArchiveGroup.objects.create(name="B1 Bulk Pub", is_active=True, is_public=True)

        self.cat1 = MaterialCategory.objects.create(name="B1 Cat 1", is_active=True)
        self.col1 = MaterialCollection.objects.create(name="B1 Col 1", created_by=self.owner)
        self.col1.groups.add(self.group_priv)
        self.folder1 = Folder.objects.create(group=self.group_priv, name="B1 Target Folder", created_by=self.owner)

        self.mat1, _ = _make_material("Bulk Item 1", self.owner, [self.group_priv], tags="Alpha, Beta")
        self.mat2, _ = _make_material("Bulk Item 2", self.owner, [self.group_priv], tags="Beta, Gamma")
        _, self.owner_tok = PersonalAccessToken.create_token(
            user=self.owner, name="B1BulkTok", scopes=["read", "write", "delete"]
        )

    def test_web_bulk_organize_nojs_roundtrip_conflict_409_and_confirm_public(self):
        self.client.force_login(self.owner)
        tok1 = version_token_for_datetime(self.mat1.updated_at)
        tok2 = version_token_for_datetime(self.mat2.updated_at)

        # Preview step with full organize options (tags add, record_type, document_date, category, folder_id, groups add, collections add)
        preview = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(self.mat1.pk), str(self.mat2.pk)],
                f"expected_updated_at_{self.mat1.pk}": tok1,
                f"expected_updated_at_{self.mat2.pk}": tok2,
                "action": "organize",
                "tags_mode": "add",
                "tags_value": "Delta",
                "record_type": Material.RecordType.PROJECT,
                "document_date": "2026-05-01",
                "category": str(self.cat1.pk),
                "folder_id": str(self.folder1.pk),
                "groups_mode": "add",
                "group_ids": [str(self.group_pub.pk)],
                "add_collection_ids": [str(self.col1.pk)],
            },
        )
        self.assertEqual(preview.status_code, 200)
        preview_html = preview.content.decode()
        self.assertIn("确认批量操作", preview_html)
        self.assertIn('id="id_confirm_public"', preview_html)

        # Confirmed WITHOUT confirm_public -> blocked (200)
        blocked_pub = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(self.mat1.pk), str(self.mat2.pk)],
                f"expected_updated_at_{self.mat1.pk}": tok1,
                f"expected_updated_at_{self.mat2.pk}": tok2,
                "action": "organize",
                "tags_mode": "add",
                "tags_value": "Delta",
                "record_type": Material.RecordType.PROJECT,
                "document_date": "2026-05-01",
                "category": str(self.cat1.pk),
                "folder_id": str(self.folder1.pk),
                "groups_mode": "add",
                "group_ids": [str(self.group_pub.pk)],
                "add_collection_ids": [str(self.col1.pk)],
                "confirmed": "yes",
            },
        )
        self.assertEqual(blocked_pub.status_code, 200)
        self.assertIn("公开访问确认", blocked_pub.content.decode())

        # Stale optimistic lock token -> HTTP 409 conflict banner
        stale_resp = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(self.mat1.pk), str(self.mat2.pk)],
                f"expected_updated_at_{self.mat1.pk}": "0",
                f"expected_updated_at_{self.mat2.pk}": tok2,
                "action": "organize",
                "tags_mode": "add",
                "tags_value": "Delta",
                "confirmed": "yes",
                "confirm_public": "yes",
            },
        )
        self.assertEqual(stale_resp.status_code, 409)
        self.assertIn("HTTP 409", stale_resp.content.decode())

        # Valid confirmed + confirm_public -> commits atomically + AuditLog diffs
        with patch("library.views.enqueue_index_versions"):
            ok_resp = self.client.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(self.mat1.pk), str(self.mat2.pk)],
                    f"expected_updated_at_{self.mat1.pk}": tok1,
                    f"expected_updated_at_{self.mat2.pk}": tok2,
                    "action": "organize",
                    "tags_mode": "add",
                    "tags_value": "Delta",
                    "record_type": Material.RecordType.PROJECT,
                    "document_date": "2026-05-01",
                    "category": str(self.cat1.pk),
                    "folder_id": str(self.folder1.pk),
                    "groups_mode": "add",
                    "group_ids": [str(self.group_pub.pk)],
                    "add_collection_ids": [str(self.col1.pk)],
                    "confirmed": "yes",
                    "confirm_public": "yes",
                },
            )
        self.assertRedirects(ok_resp, reverse("home"), fetch_redirect_response=False)
        self.mat1.refresh_from_db()
        self.mat2.refresh_from_db()
        self.assertEqual(self.mat1.record_type, Material.RecordType.PROJECT)
        self.assertEqual(self.mat1.document_date.isoformat(), "2026-05-01")
        self.assertEqual(self.mat1.folder_id, self.folder1.pk)
        self.assertEqual(self.mat1.category_id, self.cat1.pk)
        self.assertIn("Delta", self.mat1.tags)
        self.assertIn("Alpha", self.mat1.tags)
        self.assertTrue(self.mat1.groups.filter(pk=self.group_pub.pk).exists())
        self.assertTrue(self.mat2.collections.filter(pk=self.col1.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="material.batch_organize", object_id=str(self.mat1.pk)).exists())

    def test_api_batch_organize_parity_tags_record_type_date_and_limits(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.owner_tok}"}
        with patch("library.views.enqueue_index_versions"):
            # Tags remove & record_type & document_date update
            resp = self.client.post(
                "/api/v1/materials/batch-organize/",
                data=json.dumps(
                    {
                        "items": [
                            {"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()},
                            {"material_id": self.mat2.pk, "expected_updated_at": self.mat2.updated_at.isoformat()},
                        ],
                        "operations": {
                            "remove_tags": ["Beta"],
                            "add_tags": ["Omega"],
                            "record_type": "code_data",
                            "document_date": "2025-11-11",
                            "folder_id": self.folder1.pk,
                        },
                    }
                ),
                content_type="application/json",
                **headers,
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.mat1.refresh_from_db()
        self.mat2.refresh_from_db()
        self.assertEqual(self.mat1.tags, "Alpha, Omega")
        self.assertEqual(self.mat2.tags, "Gamma, Omega")
        self.assertEqual(self.mat1.record_type, "code_data")
        self.assertEqual(self.mat2.document_date.isoformat(), "2025-11-11")

        # Overwrite tags via tags_mode=overwrite + tags
        with patch("library.views.enqueue_index_versions"):
            resp_ow = self.client.post(
                "/api/v1/materials/batch-organize/",
                data=json.dumps(
                    {
                        "items": [
                            {"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}
                        ],
                        "operations": {"tags_mode": "overwrite", "tags": ["ReplacedTag"]},
                    }
                ),
                content_type="application/json",
                **headers,
            )
        self.assertEqual(resp_ow.status_code, 200)
        self.mat1.refresh_from_db()
        self.assertEqual(self.mat1.tags, "ReplacedTag")

        # 201 items rejected cleanly
        too_many = [{"material_id": idx + 1, "expected_updated_at": "1"} for idx in range(201)]
        resp_201 = self.client.post(
            "/api/v1/materials/batch-organize/",
            data=json.dumps({"items": too_many, "operations": {"tags_mode": "overwrite", "tags": ["X"]}}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(resp_201.status_code, 400)

    def test_web_folder_action_and_batch_folders_depth_20_and_path_2048_guardrails(self):
        self.client.force_login(self.owner)
        # Build depth-20 chain
        parent = None
        chain = []
        for depth in range(1, MAX_FOLDER_DEPTH + 1):
            node = Folder.objects.create(group=self.group_priv, parent=parent, name=f"D{depth}", created_by=self.owner)
            chain.append(node)
            parent = node

        # Creating depth 21 via web folder_action -> blocked with error message
        resp_d21 = self.client.post(
            reverse("folder_create", args=[self.group_priv.pk, chain[-1].pk]),
            {"name": "D21"},
        )
        self.assertEqual(resp_d21.status_code, 200)
        self.assertIn("超出限制", resp_d21.content.decode())
        self.assertFalse(Folder.objects.filter(group=self.group_priv, name="D21").exists())

        # Moving a 3-level subtree under D18 (depth 18 + 3 = 21 > 20) via folder_action AND batch_folders -> blocked
        sub_root = Folder.objects.create(group=self.group_priv, name="SubRoot", created_by=self.owner)
        sub_mid = Folder.objects.create(group=self.group_priv, parent=sub_root, name="SubMid", created_by=self.owner)
        Folder.objects.create(group=self.group_priv, parent=sub_mid, name="SubLeaf", created_by=self.owner)

        resp_move = self.client.post(
            reverse("folder_move", args=[self.group_priv.pk, sub_root.pk]),
            {"parent": str(chain[17].pk), "name": sub_root.name},
        )
        self.assertEqual(resp_move.status_code, 200)
        self.assertIn("超出限制", resp_move.content.decode())

        resp_batch_move = self.client.post(
            reverse("batch_folders"),
            {"folders": [str(sub_root.pk)], "operation": "move", "parent": str(chain[17].pk), "confirmed": "yes"},
        )
        self.assertEqual(resp_batch_move.status_code, 200)
        self.assertIn("超出限制", resp_batch_move.content.decode())

        # Path length > 2048 guardrail
        long_seg = "x" * 150
        p = None
        for idx in range(13):
            p = Folder.objects.create(group=self.group_priv, parent=p, name=f"{idx}_{long_seg}", created_by=self.owner)
        # 13 * 153 = ~1989 chars; adding another 150-char child exceeds 2048
        resp_path_limit = self.client.post(
            reverse("folder_create", args=[self.group_priv.pk, p.pk]),
            {"name": long_seg},
        )
        self.assertEqual(resp_path_limit.status_code, 200)
        self.assertIn(str(MAX_FOLDER_PATH_LENGTH), resp_path_limit.content.decode())


class B1SearchFiltersDirectoryAndAuditTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _verified_user("b1_sf_staff", is_staff=True)
        self.member = _verified_user("b1_sf_member")
        self.group_a = ArchiveGroup.objects.create(name="B1 Search Group A", is_active=True)
        self.group_a.members.add(self.member)
        self.group_b = ArchiveGroup.objects.create(name="B1 Search Group B", is_active=True)
        self.group_b.members.add(self.member)

        self.parent_f = Folder.objects.create(group=self.group_a, name="ParentF", created_by=self.member)
        self.child_f = Folder.objects.create(
            group=self.group_a, parent=self.parent_f, name="ChildF", created_by=self.member
        )
        self.other_f = Folder.objects.create(group=self.group_b, name="GroupB_F", created_by=self.member)

        self.m_parent, _ = _make_material(
            "Parent Ready AI",
            self.member,
            [self.group_a],
            folder=self.parent_f,
            tags="AI, Benchmark",
            file_name="parent_ai.txt",
            file_bytes=b"alpha" * 20,
            status=MaterialVersion.Status.READY,
        )
        self.m_child_failed, _ = _make_material(
            "Child Failed AIGC",
            self.member,
            [self.group_a],
            folder=self.child_f,
            tags="AIGC, FailureTag",
            file_name="child_fail.bin",
            file_bytes=b"beta",
            status=MaterialVersion.Status.FAILED,
        )
        self.m_nofile_pub, _ = _make_material(
            "NoFile Pub AI",
            self.member,
            [self.group_a],
            folder=self.parent_f,
            tags="AI, BibOnly",
            record_type=Material.RecordType.PUBLICATION,
            file_name=None,
        )
        PublicationMetadata.objects.create(
            material=self.m_nofile_pub,
            authors="Alice Zhang",
            publication_year=2026,
            journal_name="Nature Machine Intelligence",
        )
        self.m_unfiled, _ = _make_material(
            "Unfiled GroupA Doc",
            self.member,
            [self.group_a],
            folder=None,
            tags="UnfiledTag",
            file_name="unfiled.txt",
            file_bytes=b"unfiled",
        )
        self.m_cross, _ = _make_material(
            "Cross Shared From B",
            self.member,
            [self.group_a, self.group_b],
            folder=self.other_f,
            tags="CrossTag",
            file_name="cross.txt",
            file_bytes=b"cross",
        )
        StarredMaterial.objects.create(user=self.member, material=self.m_parent)
        _, self.tok = PersonalAccessToken.create_token(user=self.member, name="B1SFTok", scopes=["read", "write"])

    def test_search_and_publications_filters_clickable_tags_and_meili_settings(self):
        # 1) search_document_for_material & update_index_settings
        doc = search_document_for_material(self.m_parent)
        self.assertEqual(doc["tags"], ["AI", "Benchmark"])
        self.assertIs(doc["has_file"], True)
        self.assertEqual(doc["status"], "ready")

        doc_nofile = search_document_for_material(self.m_nofile_pub)
        self.assertIs(doc_nofile["has_file"], False)
        self.assertEqual(doc_nofile["status"], "none")

        captured = {}

        def _fake_put(url, headers=None, json=None, timeout=None):
            captured["url"] = url
            captured["payload"] = json

            class _Resp:
                def raise_for_status(self):
                    return None

                def json(self):
                    return {"taskUid": 1}

            return _Resp()

        with (
            override_settings(MEILI_URL="http://127.0.0.1:7700"),
            patch("library.services.search._MEILI_SESSION.patch", side_effect=_fake_put),
        ):
            update_index_settings()
        filterable = captured["payload"]["filterableAttributes"]
        for attr in ("tags", "has_file", "status"):
            self.assertIn(attr, filterable)

        # 2) Exact tag match, starred=1, recursive=0/1, has_file=0/1, status=failed on Home + API
        self.client.force_login(self.member)
        home_ai = self.client.get(reverse("home"), {"tags": "AI"})
        self.assertEqual(
            {m.pk for m in home_ai.context["page_obj"]},
            {self.m_parent.pk, self.m_nofile_pub.pk},
        )
        self.assertIn('?tags=AI"', home_ai.content.decode().replace("'", '"'))

        home_starred = self.client.get(reverse("home"), {"starred": "1"})
        self.assertEqual([m.pk for m in home_starred.context["page_obj"]], [self.m_parent.pk])

        home_nonrec = self.client.get(reverse("home"), {"folder": str(self.parent_f.pk), "recursive": "0"})
        self.assertEqual(
            {m.pk for m in home_nonrec.context["page_obj"]},
            {self.m_parent.pk, self.m_nofile_pub.pk},
        )
        home_rec = self.client.get(reverse("home"), {"folder": str(self.parent_f.pk), "recursive": "1"})
        self.assertIn(self.m_child_failed.pk, {m.pk for m in home_rec.context["page_obj"]})

        home_nofile = self.client.get(reverse("home"), {"has_file": "0"})
        self.assertEqual([m.pk for m in home_nofile.context["page_obj"]], [self.m_nofile_pub.pk])

        home_failed = self.client.get(reverse("home"), {"status": "failed"})
        self.assertEqual([m.pk for m in home_failed.context["page_obj"]], [self.m_child_failed.pk])

        # Publications filters: tags, starred, has_file, status + clickable tag chips
        pub_filtered = self.client.get(reverse("publications"), {"tags": "AI", "has_file": "0"})
        self.assertEqual([m.pk for m in pub_filtered.context["page_obj"]], [self.m_nofile_pub.pk])
        self.assertIn("?tags=AI", pub_filtered.content.decode())
        pub_starred_empty = self.client.get(reverse("publications"), {"starred": "1"})
        self.assertEqual(len(pub_starred_empty.context["page_obj"]), 0)

        # API /api/v1/materials/ filter parity
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.tok}"}
        api_failed = self.client.get("/api/v1/materials/?status=failed", **headers).json()["items"]
        self.assertEqual([i["id"] for i in api_failed], [self.m_child_failed.pk])
        api_nofile = self.client.get("/api/v1/materials/?has_file=0", **headers).json()["items"]
        self.assertEqual([i["id"] for i in api_nofile], [self.m_nofile_pub.pk])
        api_nonrec = self.client.get(f"/api/v1/materials/?folder={self.parent_f.pk}&recursive=0", **headers).json()[
            "items"
        ]
        self.assertEqual({i["id"] for i in api_nonrec}, {self.m_parent.pk, self.m_nofile_pub.pk})

        # Meilisearch filter forwarding parity
        with (
            patch("library.views.search.search_materials_page", return_value=None),
            patch("library.views.search._call_search_materials", return_value=[]) as mock_search,
        ):
            self.client.get(
                reverse("home"),
                {"q": "Parent", "tags": "AI", "has_file": "1", "status": "ready"},
            )
        forwarded = mock_search.call_args.kwargs["meili_filters"]
        self.assertIn('tags = "ai"', forwarded)
        self.assertIn("has_file = true", forwarded)
        self.assertIn('status = "ready"', forwarded)

    def test_directory_unfiled_vs_cross_group_one_query_counts_sorting_and_pagination(self):
        self.client.force_login(self.member)

        # 1) Unfiled vs Cross-group split + clickable tags on directory
        root_resp = self.client.get(reverse("folder_root", args=[self.group_a.pk]))
        self.assertEqual(root_resp.status_code, 200)
        unfiled_ids = {m.pk for m in root_resp.context["unfiled_page_obj"]}
        cross_ids = {m.pk for m in root_resp.context["cross_materials"]}
        self.assertEqual(unfiled_ids, {self.m_unfiled.pk})
        self.assertEqual(cross_ids, {self.m_cross.pk})
        root_html = root_resp.content.decode()
        self.assertIn("待整理资料", root_html)
        self.assertIn("跨项目共享资料", root_html)
        self.assertIn("?tags=UnfiledTag", root_html)

        # 2) No-JS batch move-to-folder from unfiled section
        with patch("library.views.enqueue_index_versions"):
            move_resp = self.client.post(
                reverse("move_materials"),
                {
                    "materials": [str(self.m_unfiled.pk)],
                    "folder": str(self.parent_f.pk),
                    "confirmed": "yes",
                },
            )
        self.assertRedirects(
            move_resp,
            reverse("folder_browse", args=[self.group_a.pk, self.parent_f.pk]),
            fetch_redirect_response=False,
        )
        self.m_unfiled.refresh_from_db()
        self.assertEqual(self.m_unfiled.folder_id, self.parent_f.pk)

        # 3) 1-query GROUP BY folder counts regardless of folder count
        extra_folders = [
            Folder.objects.create(group=self.group_a, parent=self.parent_f, name=f"Sub_{i:02d}", created_by=self.member)
            for i in range(35)
        ]
        all_folders = [self.parent_f, self.child_f, *extra_folders]
        with CaptureQueriesContext(connection) as qctx:
            direct_counts, subtree_counts = annotate_folder_material_counts(
                self.member,
                all_folders,
                all_folders=all_folders,
            )
        self.assertLessEqual(len(qctx), 2, f"Expected O(1) GROUP BY query, ran {len(qctx)}")
        self.assertEqual(direct_counts[self.child_f.pk], 1)
        self.assertEqual(direct_counts[self.parent_f.pk], 3)
        self.assertEqual(subtree_counts[self.parent_f.pk], 4)

        # 4) Sorting + subfolder pagination preserving query params
        sorted_resp = self.client.get(
            reverse("folder_browse", args=[self.group_a.pk, self.parent_f.pk]),
            {"sort": "original_name", "folder_page": "2"},
        )
        self.assertEqual(sorted_resp.status_code, 200)
        self.assertEqual(sorted_resp.context["folder_page_obj"].number, 2)
        self.assertIn("sort=original_name", sorted_resp.content.decode())
        names = [
            m.current_version.original_name if m.current_version_id else "" for m in sorted_resp.context["page_obj"]
        ]
        self.assertEqual(names[0], "parent_ai.txt")
        self.assertEqual(names[1], "unfiled.txt")

    def test_detail_audit_diff_gated_on_can_manage_and_scrubbed(self):
        # Create another peer without manage permission on m_parent
        peer2 = _verified_user("b1_audit_peer2")
        self.group_a.members.add(peer2)

        # Edit m_parent as owner -> produces AuditLog diff
        self.client.force_login(self.member)
        with patch("library.views.enqueue_index_versions"):
            self.client.post(
                reverse("edit_material", args=[self.m_parent.pk]),
                {
                    "record_type": Material.RecordType.MATERIAL,
                    "title": "Parent Ready AI v2",
                    "description": "Updated description",
                    "tags": "AI, Benchmark, DiffTag",
                    "groups": [str(self.group_a.pk)],
                },
            )
        # Also create an AuditLog entry containing sensitive keys to verify UI scrubbing
        AuditLog.objects.create(
            actor=self.member,
            action="material.update",
            object_type="Material",
            object_id=str(self.m_parent.pk),
            details={
                "source": "agent_api",
                "token_prefix": "ti_pat_secret",
                "remote_ip": "10.20.30.40",
                "token": "ti_pat_raw_secret_123",
                "session_key": "sess_secret_xyz",
                "before": {"title": "A", "password": "pw1"},
                "after": {"title": "B", "password": "pw2"},
                "changed_fields": ["title", "password"],
            },
        )
        # Manager/uploader sees audit-history-section with diffs and zero sensitive leaks
        owner_detail = self.client.get(reverse("material_detail", args=[self.m_parent.pk])).content.decode()
        self.assertIn('id="audit-history-section"', owner_detail)
        self.assertIn('<del class="audit-diff-before">', owner_detail)
        self.assertIn('<ins class="audit-diff-after">', owner_detail)
        for leaked in ("10.20.30.40", "ti_pat_raw_secret_123", "ti_pat_secret", "sess_secret_xyz", "pw1", "pw2"):
            self.assertNotIn(leaked, owner_detail)

        # Verify scrubbing helper directly too
        hist = get_material_audit_history(self.m_parent)
        self.assertTrue(any(e["has_diffs"] for e in hist))
        scrubbed = scrub_audit_details_for_display({"remote_ip": "1.2.3.4", "title": "Safe", "token": "abc"})
        self.assertEqual(scrubbed, {"title": "Safe"})

        # Non-manager peer2 MUST NOT see audit-history-section
        self.client.force_login(peer2)
        peer_detail = self.client.get(reverse("material_detail", args=[self.m_parent.pk])).content.decode()
        self.assertNotIn('id="audit-history-section"', peer_detail)


class B1ApiCliMcpAndVersionNotesTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _verified_user("b1_api_staff", is_staff=True)
        self.alice = _verified_user("b1_api_alice")
        self.bob = _verified_user("b1_api_bob")

        self.group = ArchiveGroup.objects.create(name="B1 API Group", is_active=True)
        self.group.members.add(self.alice, self.bob)
        self.folder = Folder.objects.create(group=self.group, name="B1_DL_Folder", created_by=self.alice)
        self.sub = Folder.objects.create(group=self.group, parent=self.folder, name="Sub", created_by=self.alice)

        self.mat_alice, self.ver_alice = _make_material(
            "Alice API Doc",
            self.alice,
            [self.group],
            folder=self.sub,
            file_name="alice.txt",
            file_bytes=b"alice-v1-bytes",
        )
        self.mat_bob_del, _ = _make_material(
            "Bob Deleted Doc",
            self.bob,
            [self.group],
            file_name="bob.txt",
            file_bytes=b"bob-deleted",
            deleted=True,
        )
        self.mat_alice_del, _ = _make_material(
            "Alice Deleted Doc",
            self.alice,
            [self.group],
            file_name="alice_del.txt",
            file_bytes=b"alice-deleted",
            deleted=True,
        )
        _, self.alice_tok = PersonalAccessToken.create_token(
            user=self.alice, name="AliceB1Tok", scopes=["read", "write", "delete"]
        )
        _, self.staff_tok = PersonalAccessToken.create_token(
            user=self.staff, name="StaffB1Tok", scopes=["read", "write", "delete"]
        )

    def test_api_v1_b1_endpoints_recycle_bin_404_and_openapi_parity(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.alice_tok}"}

        # 1) /api/v1/recycle-bin/* still strictly 404
        self.assertEqual(self.client.get("/api/v1/recycle-bin/", **headers).status_code, 404)
        self.assertEqual(
            self.client.post(
                "/api/v1/recycle-bin/purge/", data=json.dumps({}), content_type="application/json", **headers
            ).status_code,
            404,
        )

        # 2) GET /api/v1/materials/deleted/ scoped to own deleted materials for regular user
        del_resp = self.client.get("/api/v1/materials/deleted/", **headers)
        self.assertEqual(del_resp.status_code, 200)
        del_ids = [item["id"] for item in del_resp.json()["items"]]
        self.assertEqual(del_ids, [self.mat_alice_del.pk])
        self.assertTrue(del_resp.json()["items"][0]["can_restore"])

        # Staff sees both deleted items
        staff_del = self.client.get("/api/v1/materials/deleted/", HTTP_AUTHORIZATION=f"Bearer {self.staff_tok}").json()[
            "items"
        ]
        self.assertEqual({item["id"] for item in staff_del}, {self.mat_alice_del.pk, self.mat_bob_del.pk})

        # 3) Version replace + version restore + change_note/version_label + 409 lock + version retry
        with patch("library.views._helpers._enqueue_processing"):
            rep_resp = self.client.post(
                f"/api/v1/materials/{self.mat_alice.pk}/replace/",
                {
                    "expected_updated_at": self.mat_alice.updated_at.isoformat(),
                    "change_note": "API 修订说明",
                    "version_label": "v2-API",
                    "file": SimpleUploadedFile("alice_v2.txt", b"alice-v2-bytes", content_type="text/plain"),
                },
                **headers,
            )
        self.assertEqual(rep_resp.status_code, 200, rep_resp.content)
        self.assertEqual(rep_resp.json()["current_version"]["change_note"], "API 修订说明")
        self.assertEqual(rep_resp.json()["current_version"]["version_label"], "v2-API")

        # Over-length change_note (>300) or version_label (>64) rejected cleanly
        bad_note = self.client.post(
            f"/api/v1/materials/{self.mat_alice.pk}/versions/{self.ver_alice.pk}/restore/",
            data=json.dumps({"expected_updated_at": rep_resp.json()["version_token"], "change_note": "a" * 301}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(bad_note.status_code, 400)

        # Stale expected_updated_at -> 409 on version restore
        stale_restore = self.client.post(
            f"/api/v1/materials/{self.mat_alice.pk}/versions/{self.ver_alice.pk}/restore/",
            data=json.dumps({"expected_updated_at": "1"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(stale_restore.status_code, 409)

        with patch("library.views._helpers._enqueue_processing"):
            v_rest = self.client.post(
                f"/api/v1/materials/{self.mat_alice.pk}/versions/{self.ver_alice.pk}/restore/",
                data=json.dumps(
                    {
                        "expected_updated_at": rep_resp.json()["version_token"],
                        "change_note": "回退到 v1",
                        "version_label": "Rollback-1",
                    }
                ),
                content_type="application/json",
                **headers,
            )
        self.assertEqual(v_rest.status_code, 200, v_rest.content)
        self.assertEqual(v_rest.json()["current_version"]["version_number"], 3)
        self.assertEqual(v_rest.json()["current_version"]["change_note"], "回退到 v1")
        self.assertEqual(v_rest.json()["current_version"]["version_label"], "Rollback-1")

        # Version retry: READY rejected (400), FAILED succeeds (200 -> PENDING)
        ready_retry = self.client.post(
            f"/api/v1/materials/{self.mat_alice.pk}/versions/{self.ver_alice.pk}/retry/",
            data=json.dumps({}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(ready_retry.status_code, 400)

        v3 = MaterialVersion.objects.get(material=self.mat_alice, version_number=3)
        v3.status = MaterialVersion.Status.FAILED
        v3.error_message = "ParseError"
        v3.save(update_fields=["status", "error_message"])
        with patch("library.views._helpers._enqueue_processing"):
            ok_retry = self.client.post(
                f"/api/v1/materials/{self.mat_alice.pk}/versions/{v3.pk}/retry/",
                data=json.dumps({}),
                content_type="application/json",
                **headers,
            )
        self.assertEqual(ok_retry.status_code, 200)
        self.assertEqual(ok_retry.json()["status"], MaterialVersion.Status.PENDING)

        # 4) Batch status endpoint & ownership isolation (use a READY material so effective status is READY)
        mat_ready, _ = _make_material("Batch Ready Doc", self.alice, [self.group], file_name="b_ready.txt")
        batch = UploadBatch.objects.create(created_by=self.alice, title="B1 Batch")
        UploadBatchItem.objects.create(batch=batch, material=mat_ready, original_name="b_ready.txt", status="ready")
        b_stat = self.client.get(f"/api/v1/batches/{batch.pk}/status/", **headers)
        self.assertEqual(b_stat.status_code, 200)
        self.assertEqual(b_stat.json()["total_count"], 1)
        self.assertTrue(b_stat.json()["is_terminal"])

        _, bob_tok = PersonalAccessToken.create_token(user=self.bob, name="BobB1Tok", scopes=["read"])
        self.assertEqual(
            self.client.get(f"/api/v1/batches/{batch.pk}/status/", HTTP_AUTHORIZATION=f"Bearer {bob_tok}").status_code,
            404,
        )

        # 5) Folder ZIP download endpoint
        dl_resp = self.client.get(f"/api/v1/folders/{self.folder.pk}/download/", **headers)
        self.assertEqual(dl_resp.status_code, 200)
        zip_bytes = b"".join(dl_resp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.endswith("alice.txt") for n in names), names)

        # 6) OpenAPI schema includes all new B1 paths
        schema = build_openapi_schema()
        for expected_path in (
            "/api/v1/materials/deleted/",
            "/api/v1/materials/{material_id}/versions/{version_id}/restore/",
            "/api/v1/materials/{material_id}/versions/{version_id}/retry/",
            "/api/v1/batches/{batch_id}/status/",
            "/api/v1/folders/{folder_id}/download/",
        ):
            self.assertIn(expected_path, schema["paths"])
        self.assertNotIn("/api/v1/recycle-bin/", schema["paths"])

    def test_cli_and_mcp_b1_commands_and_tool_parity(self):
        import importlib.util

        scripts_dir = Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts"
        cli_spec = importlib.util.spec_from_file_location("b1_teaminfo_cli", scripts_dir / "teaminfo_cli.py")
        teaminfo_cli = importlib.util.module_from_spec(cli_spec)
        assert cli_spec and cli_spec.loader
        cli_spec.loader.exec_module(teaminfo_cli)

        mcp_spec = importlib.util.spec_from_file_location("b1_teaminfo_mcp", scripts_dir / "teaminfo_mcp.py")
        teaminfo_mcp = importlib.util.module_from_spec(mcp_spec)
        assert mcp_spec and mcp_spec.loader
        mcp_spec.loader.exec_module(teaminfo_mcp)

        # Verify CLI parser accepts all B1 subcommands & flags
        parser = teaminfo_cli.build_parser()
        for argv in (
            ["deleted-list", "--q", "draft", "--page", "1", "--page-size", "10", "--json"],
            ["batch-status", "42", "--json"],
            [
                "version-restore",
                "10",
                "20",
                "--expected-updated-at",
                "123",
                "--change-note",
                "n",
                "--version-label",
                "l",
            ],
            ["version-retry", "10", "20", "--json"],
            ["folder-create", "1", "NewDir", "--parent-id", "2"],
            ["folder-rename", "2", "RenamedDir", "--expected-updated-at", "123"],
            ["folder-move", "2", "--to-root", "--expected-updated-at", "123"],
            ["folder-delete", "2"],
            ["folder-restore", "2", "--to-root"],
            ["folder-download", "2", "-o", "/tmp/out.zip"],
            [
                "replace",
                "10",
                "/tmp/a.txt",
                "--expected-updated-at",
                "123",
                "--change-note",
                "c",
                "--version-label",
                "v2",
            ],
            ["upload", "/tmp/a.txt", "--group", "1", "--change-note", "init", "--version-label", "v1", "--dry-run"],
        ):
            parsed = parser.parse_args(argv)
            self.assertTrue(hasattr(parsed, "handler"))

        # Verify MCP exposes B1 tools and builds matching CLI args without forbidden properties
        for tool_name in (
            "teaminfo_deleted_list",
            "teaminfo_batch_status",
            "teaminfo_version_replace",
            "teaminfo_version_restore",
            "teaminfo_version_retry",
            "teaminfo_folder_create",
            "teaminfo_folder_rename",
            "teaminfo_folder_move",
            "teaminfo_folder_delete",
            "teaminfo_folder_restore",
            "teaminfo_folder_download",
            "teaminfo_star",
            "teaminfo_unstar",
            "teaminfo_annotate_add",
            "teaminfo_annotate_delete",
            "teaminfo_relate_add",
            "teaminfo_relate_delete",
        ):
            self.assertIn(tool_name, teaminfo_mcp.TOOL_SPECS)
            spec = teaminfo_mcp.TOOL_SPECS[tool_name]
            props = spec["inputSchema"].get("properties", {})
            self.assertNotIn("token", props)
            self.assertNotIn("hard_purge", props)

        self.assertEqual(
            teaminfo_mcp._build_version_restore_args(
                {
                    "material_id": 7,
                    "version_id": 3,
                    "expected_updated_at": "999",
                    "change_note": "note",
                    "version_label": "lbl",
                }
            )[0],
            [
                "version-restore",
                "--expected-updated-at=999",
                "--change-note=note",
                "--version-label=lbl",
                "--",
                "7",
                "3",
            ],
        )
        self.assertEqual(
            teaminfo_mcp._build_version_retry_args({"material_id": 7, "version_id": 3})[0],
            ["version-retry", "--", "7", "3"],
        )
        self.assertEqual(teaminfo_mcp._build_batch_status_args({"batch_id": 99})[0], ["batch-status", "--", "99"])
        self.assertEqual(
            teaminfo_mcp._build_deleted_list_args({"q": "abc", "page": 2, "page_size": 20})[0],
            ["deleted-list", "--q=abc", "--page=2", "--page-size=20"],
        )
