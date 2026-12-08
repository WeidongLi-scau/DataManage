from datetime import timedelta
import hashlib
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.http import RawPostDataException
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.utils import timezone

from library.api.auth import parse_json_body
from library.api.openapi import OPERATION_SPECS, build_openapi_schema
from library.api.urls import urlpatterns as api_urlpatterns
from library.middleware import AgentAPIMiddleware
from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialCollection,
    MaterialRelation,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    SavedFilter,
    StarredMaterial,
    StoredFile,
    UploadBatch,
    UserAccountState,
)
from library.services.audit import describe_audit_action
from library.views._helpers import _version_token


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


User = get_user_model()


def _create_verified_user(username: str, *, is_staff=False, is_superuser=False):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    category: MaterialCategory | None = None,
    collections: list[MaterialCollection] | None = None,
    tags: str = "",
    record_type: str = Material.RecordType.MATERIAL,
    filename: str = "sample.txt",
    content: bytes = b"hello world",
    extension: str = ".txt",
):
    material = Material.objects.create(
        title=title,
        folder=folder,
        category=category,
        tags=tags,
        record_type=record_type,
        uploaded_by=uploaded_by,
    )
    material.groups.set(groups)
    if collections:
        material.collections.set(collections)
    digest = sha256_bytes(content)
    version = MaterialVersion.objects.create(
        material=material,
        version_number=1,
        original_file=SimpleUploadedFile(filename, content),
        original_name=filename,
        extension=extension,
        content_type="text/plain",
        file_size=len(content),
        sha256=digest,
        extracted_text=content.decode("utf-8", errors="replace"),
        status=MaterialVersion.Status.READY,
        created_by=uploaded_by,
    )
    material.current_version = version
    material.save(update_fields=["current_version"])
    return material, version


class AgentAPIWriteTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.staff = _create_verified_user("write_staff", is_staff=True)
        self.alice = _create_verified_user("write_alice")
        self.bob = _create_verified_user("write_bob")
        self.outsider = _create_verified_user("write_outsider")

        self.group_a = ArchiveGroup.objects.create(name="Project Alpha", is_public=False)
        self.group_a.managers.add(self.alice)
        self.group_a.members.add(self.alice, self.bob)

        self.group_b = ArchiveGroup.objects.create(name="Project Beta", is_public=False)
        self.group_b.managers.add(self.bob)
        self.group_b.members.add(self.bob)

        self.public_group = ArchiveGroup.objects.create(name="Public Commons", is_public=True)
        self.public_group.members.add(self.alice)

        self.cat1 = MaterialCategory.objects.create(name="Papers")
        self.cat2 = MaterialCategory.objects.create(name="Reports")
        self.col_a = MaterialCollection.objects.create(name="Alpha Col", created_by=self.alice)
        self.col_a.groups.add(self.group_a)
        self.col_b = MaterialCollection.objects.create(name="Beta Col", created_by=self.bob)
        self.col_b.groups.add(self.group_b)

        self.folder_a = Folder.objects.create(group=self.group_a, name="RootA", created_by=self.alice)
        self.folder_b = Folder.objects.create(group=self.group_b, name="RootB", created_by=self.bob)

        _, self.alice_read = PersonalAccessToken.create_token(user=self.alice, name="AliceRead", scopes=["read"])
        _, self.alice_write = PersonalAccessToken.create_token(
            user=self.alice, name="AliceWrite", scopes=["read", "write"]
        )
        _, self.alice_full = PersonalAccessToken.create_token(
            user=self.alice, name="AliceFull", scopes=["read", "write", "delete"]
        )
        _, self.bob_full = PersonalAccessToken.create_token(
            user=self.bob, name="BobFull", scopes=["read", "write", "delete"]
        )
        _, self.outsider_full = PersonalAccessToken.create_token(
            user=self.outsider, name="OutsiderFull", scopes=["read", "write", "delete"]
        )
        _, self.staff_full = PersonalAccessToken.create_token(
            user=self.staff, name="StaffFull", scopes=["read", "write", "delete"]
        )

    def _auth(self, raw_token: str) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}

    def _json_req(self, method: str, path: str, payload=None, *, token: str):
        fn = getattr(self.client, method.lower())
        kwargs = {**self._auth(token)}
        if payload is not None:
            kwargs["data"] = json.dumps(payload)
            kwargs["content_type"] = "application/json"
        return fn(path, **kwargs)

    def _assert_error(self, response, status: int, code: str):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response["Content-Type"].split(";")[0].strip(), "application/json")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        body = response.json()
        self.assertEqual(body["error"]["code"], code)
        self.assertIn("message", body["error"])
        self.assertIn("details", body["error"])
        return body


class MiddlewareHardeningTests(AgentAPIWriteTestBase):
    def test_bare_api_v1_db_error_returns_json_500_under_debug_true_and_false(self):
        for debug_flag in (False, True):
            with (
                self.subTest(debug=debug_flag),
                override_settings(DEBUG=debug_flag),
                patch(
                    "library.api.auth.PersonalAccessToken.objects.select_related", side_effect=RuntimeError("db down")
                ),
            ):
                client = Client(raise_request_exception=False)
                resp = client.get("/api/v1", **self._auth(self.alice_read))
                body = self._assert_error(resp, 500, "INTERNAL_ERROR")
                self.assertEqual(body["error"]["message"], "Internal server error.")


class HashCheckAndUploadTests(AgentAPIWriteTestBase):
    def test_check_hash_scope_validation_and_zero_cross_group_leakage(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            secret_bytes = b"top-secret-group-b-payload"
            secret_sha = sha256_bytes(secret_bytes)
            StoredFile.objects.create(
                sha256=secret_sha,
                file=SimpleUploadedFile("secret.bin", secret_bytes),
                file_size=len(secret_bytes),
                content_type="application/octet-stream",
            )
            _make_material(
                title="Secret Beta Doc",
                uploaded_by=self.bob,
                groups=[self.group_b],
                folder=self.folder_b,
                content=secret_bytes,
            )
            alpha_bytes = b"alpha-known-content"
            alpha_sha = sha256_bytes(alpha_bytes)
            alpha_mat, alpha_ver = _make_material(
                title="Alpha Known",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
                content=alpha_bytes,
            )

            # Read-only token rejected
            resp = self._json_req("POST", "/api/v1/materials/check-hash/", {"sha256": alpha_sha}, token=self.alice_read)
            self._assert_error(resp, 403, "SCOPE_INSUFFICIENT")

            # Validation errors
            self._assert_error(
                self._json_req("POST", "/api/v1/materials/check-hash/", {"sha256": "bad"}, token=self.alice_write),
                400,
                "VALIDATION_ERROR",
            )
            self._assert_error(
                self._json_req(
                    "POST",
                    "/api/v1/materials/check-hash/",
                    {"hashes": [alpha_sha] * 201},
                    token=self.alice_write,
                ),
                400,
                "VALIDATION_ERROR",
            )

            # Alice can see alpha_sha, MUST NOT see secret_sha existence
            resp = self._json_req(
                "POST",
                "/api/v1/materials/check-hash/",
                {"hashes": [alpha_sha.upper(), secret_sha]},
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data["has_duplicates"])
            self.assertEqual(data["duplicate_count"], 1)
            self.assertNotIn("blob_exists", json.dumps(data))
            self.assertEqual(len(data["results"]), 2)
            self.assertTrue(data["results"][0]["duplicate"])
            self.assertEqual(data["results"][0]["matches"][0]["material_id"], alpha_mat.pk)
            self.assertEqual(data["results"][0]["matches"][0]["version_id"], alpha_ver.pk)
            self.assertFalse(data["results"][1]["duplicate"])
            self.assertEqual(data["results"][1]["matches"], [])

    def test_upload_limits_dry_run_duplicate_concealment_and_commit(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(
                MEDIA_ROOT=Path(tmpdir),
                DEV_SYNC_FILE_PROCESSING=True,
                MAX_UPLOAD_SIZE=64,
                MAX_BATCH_UPLOAD_SIZE=100,
                MAX_UPLOAD_FILES=2,
            ),
        ):
            # 413 checks
            too_many = [SimpleUploadedFile(f"f{i}.txt", b"ok") for i in range(3)]
            resp = self.client.post(
                "/api/v1/materials/upload/",
                {"files": too_many, "folder_id": str(self.folder_a.pk)},
                **self._auth(self.alice_write),
            )
            self._assert_error(resp, 413, "PAYLOAD_TOO_LARGE")

            resp = self.client.post(
                "/api/v1/materials/upload/",
                {"file": SimpleUploadedFile("big.txt", b"x" * 65), "folder_id": str(self.folder_a.pk)},
                **self._auth(self.alice_write),
            )
            self._assert_error(resp, 413, "PAYLOAD_TOO_LARGE")

            resp = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "files": [
                        SimpleUploadedFile("a.txt", b"a" * 55),
                        SimpleUploadedFile("b.txt", b"b" * 55),
                    ],
                    "folder_id": str(self.folder_a.pk),
                },
                **self._auth(self.alice_write),
            )
            self._assert_error(resp, 413, "PAYLOAD_TOO_LARGE")

            # Secret material in group_b: Alice uploading identical bytes MUST NOT trigger 409 HASH_DUPLICATE
            secret_bytes = b"shared-secret-bytes"
            _make_material(
                title="Beta Only",
                uploaded_by=self.bob,
                groups=[self.group_b],
                folder=self.folder_b,
                content=secret_bytes,
            )
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(
                    "/api/v1/materials/upload/",
                    {
                        "file": SimpleUploadedFile("copy.txt", secret_bytes),
                        "folder_id": str(self.folder_a.pk),
                        "tags": "alpha, test",
                    },
                    **self._auth(self.alice_write),
                )
            self.assertEqual(resp.status_code, 201)
            uploaded_id = resp.json()["items"][0]["id"]
            self.assertTrue(
                AuditLog.objects.filter(
                    actor=self.alice,
                    action="material.upload",
                    object_id=str(uploaded_id),
                    details__source="agent_api",
                ).exists()
            )

            # Dry run on accessible duplicate -> no DB/audit side effects
            before_mats = Material.objects.count()
            before_batches = UploadBatch.objects.count()
            before_audits = AuditLog.objects.count()
            resp = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "file": SimpleUploadedFile("copy2.txt", secret_bytes),
                    "folder_id": str(self.folder_a.pk),
                    "dry_run": "true",
                },
                **self._auth(self.alice_write),
            )
            self.assertEqual(resp.status_code, 200)
            dry = resp.json()
            self.assertTrue(dry["dry_run"])
            self.assertTrue(dry["has_duplicates"])
            self.assertEqual(dry["files"][0]["matching_materials"][0]["material_id"], uploaded_id)
            self.assertEqual(Material.objects.count(), before_mats)
            self.assertEqual(UploadBatch.objects.count(), before_batches)
            self.assertEqual(AuditLog.objects.count(), before_audits)

            # Real upload of accessible duplicate without allow_duplicate -> 409 HASH_DUPLICATE
            resp = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "file": SimpleUploadedFile("copy2.txt", secret_bytes),
                    "folder_id": str(self.folder_a.pk),
                },
                **self._auth(self.alice_write),
            )
            self._assert_error(resp, 409, "HASH_DUPLICATE")

            # Real upload with allow_duplicate_hash=true alias -> 201
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(
                    "/api/v1/materials/upload/",
                    {
                        "file": SimpleUploadedFile("copy3.txt", secret_bytes),
                        "folder_id": str(self.folder_a.pk),
                        "allow_duplicate_hash": "true",
                    },
                    **self._auth(self.alice_write),
                )
            self.assertEqual(resp.status_code, 201)

            # Star toggle with explicit starred=false
            resp = self._json_req(
                "POST", f"/api/v1/materials/{uploaded_id}/star/", {"starred": True}, token=self.alice_write
            )
            self.assertTrue(resp.json()["starred"])
            resp = self._json_req(
                "POST", f"/api/v1/materials/{uploaded_id}/star/", {"starred": False}, token=self.alice_write
            )
            self.assertFalse(resp.json()["starred"])

            # Public group upload by non-member active user succeeds (Scheme A),
            # while non-member folder creation remains 403 PERMISSION_DENIED.
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(
                    "/api/v1/materials/upload/",
                    {
                        "file": SimpleUploadedFile("pub.txt", b"public"),
                        "group_ids": str(self.public_group.pk),
                    },
                    **self._auth(self.outsider_full),
                )
            self.assertEqual(resp.status_code, 201)

            folder_resp = self._json_req(
                "POST",
                f"/api/v1/projects/{self.public_group.pk}/folders/",
                {"name": "OutsiderPublicFolderDenied"},
                token=self.outsider_full,
            )
            self._assert_error(folder_resp, 403, "PERMISSION_DENIED")

            # Inaccessible folder -> 404 NOT_FOUND
            resp = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "file": SimpleUploadedFile("sec.txt", b"sec"),
                    "folder_id": str(self.folder_b.pk),
                },
                **self._auth(self.alice_write),
            )
            self._assert_error(resp, 404, "NOT_FOUND")


class ReplaceUpdateAndBatchOrganizeTests(AgentAPIWriteTestBase):
    def test_replace_requires_optimistic_lock_and_creates_new_version(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(
                MEDIA_ROOT=Path(tmpdir),
                DEV_SYNC_FILE_PROCESSING=True,
            ),
        ):
            mat, _ = _make_material(
                title="Replaceable",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
                content=b"v1-content",
            )
            # Missing expected_updated_at -> 409 + details.latest
            resp = self.client.post(
                f"/api/v1/materials/{mat.pk}/replace/",
                {"file": SimpleUploadedFile("v2.txt", b"v2-content")},
                **self._auth(self.alice_write),
            )
            err_body = self._assert_error(resp, 409, "CONFLICT_OPTIMISTIC_LOCK")
            self.assertEqual(err_body["error"]["details"]["latest"]["id"], mat.pk)
            self.assertEqual(mat.versions.count(), 1)

            # Stale token -> 409
            resp = self.client.post(
                f"/api/v1/materials/{mat.pk}/replace/",
                {"file": SimpleUploadedFile("v2.txt", b"v2-content"), "expected_updated_at": "123456"},
                **self._auth(self.alice_write),
            )
            self._assert_error(resp, 409, "CONFLICT_OPTIMISTIC_LOCK")

            # Non-owner member cannot replace -> 403
            resp = self.client.post(
                f"/api/v1/materials/{mat.pk}/replace/",
                {
                    "file": SimpleUploadedFile("v2.txt", b"v2-content"),
                    "expected_updated_at": _version_token(mat.updated_at),
                },
                **self._auth(self.bob_full),
            )
            self._assert_error(resp, 403, "PERMISSION_DENIED")

            # Valid replace using exact ISO updated_at
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(
                    f"/api/v1/materials/{mat.pk}/replace/",
                    {
                        "file": SimpleUploadedFile("v2.txt", b"v2-content"),
                        "expected_updated_at": mat.updated_at.isoformat(),
                    },
                    **self._auth(self.alice_write),
                )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(len(data["versions"]), 2)
            self.assertEqual(data["current_version"]["version_number"], 2)
            self.assertTrue(
                AuditLog.objects.filter(
                    actor=self.alice,
                    action="material.replace",
                    object_id=str(mat.pk),
                    details__source="agent_api",
                ).exists()
            )

    def test_patch_material_optimistic_lock_partial_fields_and_pub_shim(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat, _ = _make_material(
                title="Orig Title",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
                category=self.cat1,
                collections=[self.col_a],
                tags="tag1",
            )
            # Missing expected_updated_at -> 409
            resp = self._json_req(
                "PATCH",
                f"/api/v1/materials/{mat.pk}/",
                {"title": "New Title"},
                token=self.alice_write,
            )
            body = self._assert_error(resp, 409, "CONFLICT_OPTIMISTIC_LOCK")
            self.assertEqual(body["error"]["details"]["latest"]["title"], "Orig Title")

            # Cannot remove folder's owning group -> 400
            resp = self._json_req(
                "PATCH",
                f"/api/v1/materials/{mat.pk}/",
                {
                    "expected_updated_at": _version_token(mat.updated_at),
                    "group_ids": [self.public_group.pk],
                },
                token=self.alice_write,
            )
            self._assert_error(resp, 400, "VALIDATION_ERROR")

            # Cannot attach inaccessible group -> 404
            resp = self._json_req(
                "PATCH",
                f"/api/v1/materials/{mat.pk}/",
                {
                    "expected_updated_at": _version_token(mat.updated_at),
                    "group_ids": [self.group_a.pk, self.group_b.pk],
                },
                token=self.alice_write,
            )
            self._assert_error(resp, 404, "NOT_FOUND")

            # Valid partial update converting to publication + invoking _save_publication shim
            with (
                patch(
                    "library.views._save_publication", wraps=__import__("library.views").views._save_publication
                ) as pub_mock,
                patch("library.views.enqueue_index_versions") as idx_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self._json_req(
                    "PATCH",
                    f"/api/v1/materials/{mat.pk}/",
                    {
                        "expected_updated_at": _version_token(mat.updated_at),
                        "title": "Updated Paper",
                        "tags": ["nlp", "agents"],
                        "record_type": "publication",
                        "publication": {
                            "authors": "Alice; Bob",
                            "publication_year": 2026,
                            "journal_name": "ACL",
                            "doi": "10.1000/test",
                        },
                    },
                    token=self.alice_write,
                )
            self.assertEqual(resp.status_code, 200)
            pub_mock.assert_called_once()
            idx_mock.assert_called_once()
            res = resp.json()
            self.assertEqual(res["title"], "Updated Paper")
            self.assertEqual(res["tags"], ["nlp", "agents"])
            self.assertEqual(res["publication"]["doi"], "10.1000/test")
            self.assertEqual(res["category_id"], self.cat1.pk)

    def test_batch_organize_dry_run_atomic_rollback_and_cross_group_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            m1, _ = _make_material(
                title="Batch 1",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
                tags="init",
            )
            m2, _ = _make_material(
                title="Batch 2",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
                collections=[self.col_a],
                tags="init",
            )
            sub_a = Folder.objects.create(group=self.group_a, parent=self.folder_a, name="SubA", created_by=self.alice)

            # Dry run makes zero DB/audit mutations
            before_audit = AuditLog.objects.count()
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {"material_id": m1.pk, "expected_updated_at": _version_token(m1.updated_at)},
                        {"material_id": m2.pk, "expected_updated_at": _version_token(m2.updated_at)},
                    ],
                    "operations": {
                        "folder_id": sub_a.pk,
                        "category_id": self.cat2.pk,
                        "add_tags": ["curated"],
                    },
                    "dry_run": True,
                },
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["dry_run"])
            m1.refresh_from_db()
            self.assertEqual(m1.folder_id, self.folder_a.pk)
            self.assertEqual(AuditLog.objects.count(), before_audit)

            # Partial conflict: m1 valid, m2 stale -> 409 and m1 NOT mutated!
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {"material_id": m1.pk, "expected_updated_at": _version_token(m1.updated_at)},
                        {"material_id": m2.pk, "expected_updated_at": "999999"},
                    ],
                    "operations": {"folder_id": sub_a.pk, "category_id": self.cat2.pk},
                },
                token=self.alice_write,
            )
            err_body = self._assert_error(resp, 409, "CONFLICT_OPTIMISTIC_LOCK")
            self.assertEqual(len(err_body["error"]["details"]["conflicts"]), 1)
            self.assertEqual(err_body["error"]["details"]["conflicts"][0]["material_id"], m2.pk)
            self.assertEqual(
                err_body["error"]["details"]["conflicts"][0]["current_version_token"],
                _version_token(m2.updated_at),
            )
            m1.refresh_from_db()
            self.assertEqual(m1.folder_id, self.folder_a.pk)
            self.assertIsNone(m1.category_id)

            # Successful atomic batch organize
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {"material_id": m1.pk, "expected_updated_at": _version_token(m1.updated_at)},
                        {"material_id": m2.pk, "expected_updated_at": _version_token(m2.updated_at)},
                    ],
                    "operations": {
                        "folder_id": sub_a.pk,
                        "category_id": self.cat2.pk,
                        "add_tags": ["curated"],
                        "remove_tags": ["init"],
                    },
                },
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 200)
            m1.refresh_from_db()
            m2.refresh_from_db()
            self.assertEqual(m1.folder_id, sub_a.pk)
            self.assertEqual(m1.category_id, self.cat2.pk)
            self.assertEqual(m1.tags, "curated")
            self.assertEqual(m2.folder_id, sub_a.pk)
            self.assertNotEqual(describe_audit_action("material.batch_organize")[0], "其他")

            # Cross-project move: inaccessible folder -> 404; accessible public folder -> 403 for non-staff
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [{"material_id": m2.pk, "expected_updated_at": _version_token(m2.updated_at)}],
                    "operations": {"folder_id": self.folder_b.pk},
                    "authorization_confirmed": True,
                },
                token=self.alice_write,
            )
            self._assert_error(resp, 404, "NOT_FOUND")

            public_folder = Folder.objects.create(group=self.public_group, name="PubFolder", created_by=self.alice)
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [{"material_id": m2.pk, "expected_updated_at": _version_token(m2.updated_at)}],
                    "operations": {"folder_id": public_folder.pk},
                    "authorization_confirmed": True,
                },
                token=self.alice_write,
            )
            self._assert_error(resp, 403, "PERMISSION_DENIED")

            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [{"material_id": m2.pk, "expected_updated_at": _version_token(m2.updated_at)}],
                    "operations": {"folder_id": self.folder_b.pk},
                },
                token=self.staff_full,
            )
            self._assert_error(resp, 400, "VALIDATION_ERROR")

            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [{"material_id": m2.pk, "expected_updated_at": _version_token(m2.updated_at)}],
                    "operations": {"folder_id": self.folder_b.pk},
                    "authorization_confirmed": True,
                },
                token=self.staff_full,
            )
            self.assertEqual(resp.status_code, 200)
            m2.refresh_from_db()
            self.assertEqual(m2.folder_id, self.folder_b.pk)
            self.assertEqual(list(m2.groups.values_list("pk", flat=True)), [self.group_b.pk])
            self.assertEqual(m2.collections.count(), 0)


class FolderWriteTests(AgentAPIWriteTestBase):
    def test_folder_create_depth_duplicate_and_patch_optimistic_lock(self):
        # Create root & child
        resp = self._json_req(
            "POST",
            f"/api/v1/projects/{self.group_a.pk}/folders/",
            {"name": "Experiments", "parent_id": self.folder_a.pk, "description": "Lab notes"},
            token=self.alice_write,
        )
        self.assertEqual(resp.status_code, 201)
        created = resp.json()
        self.assertEqual(created["parent_id"], self.folder_a.pk)

        # Duplicate active name -> 400
        resp = self._json_req(
            "POST",
            f"/api/v1/projects/{self.group_a.pk}/folders/",
            {"name": "experiments", "parent_id": self.folder_a.pk},
            token=self.alice_write,
        )
        self._assert_error(resp, 400, "VALIDATION_ERROR")

        # Depth > 20 -> 400
        parent = Folder.objects.get(pk=created["id"])
        for level in range(3, 21):
            parent = Folder.objects.create(group=self.group_a, parent=parent, name=f"L{level}", created_by=self.alice)
        resp = self._json_req(
            "POST",
            f"/api/v1/projects/{self.group_a.pk}/folders/",
            {"name": "L21", "parent_id": parent.pk},
            token=self.alice_write,
        )
        self._assert_error(resp, 400, "VALIDATION_ERROR")

        # PATCH missing expected_updated_at -> 409 + latest
        resp = self._json_req(
            "PATCH",
            f"/api/v1/folders/{created['id']}/",
            {"name": "Renamed"},
            token=self.alice_write,
        )
        err_body = self._assert_error(resp, 409, "CONFLICT_OPTIMISTIC_LOCK")
        self.assertEqual(err_body["error"]["details"]["latest"]["id"], created["id"])

        # Self/descendant cycle check -> 400
        child = Folder.objects.filter(parent_id=created["id"]).first()
        resp = self._json_req(
            "PATCH",
            f"/api/v1/folders/{created['id']}/",
            {"expected_updated_at": created["version_token"], "parent_id": child.pk},
            token=self.alice_write,
        )
        self._assert_error(resp, 400, "VALIDATION_ERROR")

        # Valid rename + move to root
        resp = self._json_req(
            "PATCH",
            f"/api/v1/folders/{created['id']}/",
            {"expected_updated_at": created["version_token"], "name": "Experiments Renamed", "parent_id": None},
            token=self.alice_write,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["name"], "Experiments Renamed")
        self.assertIsNone(resp.json()["parent_id"])

        # Cross-group folder move with deleted subfolder guard + success
        deleted_sub = Folder.objects.create(
            group=self.group_a,
            parent_id=created["id"],
            name="DeletedSub",
            created_by=self.alice,
            deleted_at="2026-01-01T00:00:00Z",
        )
        folder_obj = Folder.objects.get(pk=created["id"])
        resp = self._json_req(
            "PATCH",
            f"/api/v1/folders/{folder_obj.pk}/",
            {
                "expected_updated_at": _version_token(folder_obj.updated_at),
                "parent_id": self.folder_b.pk,
                "authorization_confirmed": True,
            },
            token=self.staff_full,
        )
        self._assert_error(resp, 400, "VALIDATION_ERROR")
        deleted_sub.delete()

        # Put material in folder_obj and cross-move cleanly as staff
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat, _ = _make_material(
                title="MovedWithFolder",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=folder_obj,
                collections=[self.col_a],
            )
            resp = self._json_req(
                "PATCH",
                f"/api/v1/folders/{folder_obj.pk}/",
                {
                    "expected_updated_at": _version_token(folder_obj.updated_at),
                    "parent_id": self.folder_b.pk,
                    "authorization_confirmed": True,
                },
                token=self.staff_full,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["group_id"], self.group_b.pk)
            mat.refresh_from_db()
            self.assertEqual(list(mat.groups.values_list("pk", flat=True)), [self.group_b.pk])
            self.assertEqual(mat.collections.count(), 0)


class CollaborationAndBibImportTests(AgentAPIWriteTestBase):
    def test_star_saved_filter_annotations_relations_and_bib_import(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            m1, v1 = _make_material(
                title="Paper 1",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
            )
            v2 = MaterialVersion.objects.create(
                material=m1,
                version_number=2,
                original_file=SimpleUploadedFile("v2.txt", b"v2"),
                original_name="v2.txt",
                extension=".txt",
                content_type="text/plain",
                file_size=2,
                sha256=sha256_bytes(b"v2"),
                status=MaterialVersion.Status.READY,
                created_by=self.alice,
            )
            m1.current_version = v2
            m1.save(update_fields=["current_version"])

            m2, _ = _make_material(
                title="Paper 2",
                uploaded_by=self.bob,
                groups=[self.group_a],
                folder=self.folder_a,
            )
            m_secret, _ = _make_material(
                title="Secret Beta",
                uploaded_by=self.bob,
                groups=[self.group_b],
                folder=self.folder_b,
            )

            # Star POST & DELETE
            resp = self._json_req("POST", f"/api/v1/materials/{m1.pk}/star/", {}, token=self.alice_write)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["starred"])
            self.assertTrue(StarredMaterial.objects.filter(user=self.alice, material=m1).exists())

            resp = self._json_req("DELETE", f"/api/v1/materials/{m1.pk}/star/", token=self.alice_write)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()["starred"])

            # SavedFilter CRUD & isolation
            resp = self._json_req(
                "POST",
                "/api/v1/filters/saved/",
                {"name": "Alpha PDFs", "query_string": "?q=transformer&type=pdf&evil=ignored"},
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 201)
            sf = resp.json()
            self.assertEqual(sf["query_string"], "q=transformer&type=pdf")
            self.assertNotEqual(describe_audit_action("saved_filter.create")[0], "其他")

            # Bob cannot see/edit Alice's saved filter -> 404
            self._assert_error(
                self._json_req("PATCH", f"/api/v1/filters/saved/{sf['id']}/", {"name": "Steal"}, token=self.bob_full),
                404,
                "NOT_FOUND",
            )
            resp = self._json_req(
                "PATCH",
                f"/api/v1/filters/saved/{sf['id']}/",
                {"name": "Alpha PDFs v2", "expected_updated_at": sf["version_token"]},
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["name"], "Alpha PDFs v2")

            resp = self._json_req("DELETE", f"/api/v1/filters/saved/{sf['id']}/", token=self.alice_write)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(SavedFilter.objects.filter(pk=sf["id"]).exists())

            # Annotations CRUD (version-bound v1)
            resp = self._json_req(
                "POST",
                f"/api/v1/materials/{m1.pk}/annotations/",
                {"body": "Check equation 2", "version_number": 1},
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 201)
            ann = resp.json()
            self.assertEqual(ann["version_id"], v1.pk)
            self.assertEqual(ann["version_number"], 1)

            # Read with read-only token
            resp = self._json_req(
                "GET", f"/api/v1/materials/{m1.pk}/annotations/?version_number=1", token=self.alice_read
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(resp.json()["annotations"]), 1)

            # Bob cannot edit Alice's annotation -> 403
            self._assert_error(
                self._json_req("PATCH", f"/api/v1/annotations/{ann['id']}/", {"body": "Hack"}, token=self.bob_full),
                403,
                "PERMISSION_DENIED",
            )
            # Missing expected_updated_at -> 409 CONFLICT_OPTIMISTIC_LOCK
            err_ann_missing = self._assert_error(
                self._json_req(
                    "PATCH",
                    f"/api/v1/annotations/{ann['id']}/",
                    {"body": "Missing lock"},
                    token=self.alice_write,
                ),
                409,
                "CONFLICT_OPTIMISTIC_LOCK",
            )
            self.assertEqual(err_ann_missing["error"]["details"]["reason"], "missing_expected_updated_at")

            # Alice edits & deletes
            resp = self._json_req(
                "PATCH",
                f"/api/v1/annotations/{ann['id']}/",
                {"body": "Updated note", "version_id": v2.pk, "expected_updated_at": ann["version_token"]},
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["version_number"], 2)
            resp = self._json_req("DELETE", f"/api/v1/annotations/{ann['id']}/", token=self.alice_write)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(MaterialAnnotation.objects.filter(pk=ann["id"]).exists())

            # Relations GET / POST / DELETE
            self._assert_error(
                self._json_req(
                    "POST",
                    f"/api/v1/materials/{m1.pk}/relations/",
                    {"target_material_id": m1.pk},
                    token=self.alice_write,
                ),
                400,
                "VALIDATION_ERROR",
            )
            self._assert_error(
                self._json_req(
                    "POST",
                    f"/api/v1/materials/{m1.pk}/relations/",
                    {"target_material_id": m_secret.pk},
                    token=self.alice_write,
                ),
                404,
                "NOT_FOUND",
            )
            resp = self._json_req(
                "POST",
                f"/api/v1/materials/{m1.pk}/relations/",
                {"target_material_id": m2.pk, "relation_type": "paper_code"},
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 201)
            rel_id = resp.json()["relation"]["id"]

            # Reverse link already exists -> 200 created=False
            resp = self._json_req(
                "POST",
                f"/api/v1/materials/{m2.pk}/relations/",
                {"target_material_id": m1.pk, "relation_type": "related"},
                token=self.bob_full,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()["created"])

            # GET from m2 shows incoming relation
            resp = self._json_req("GET", f"/api/v1/materials/{m2.pk}/relations/", token=self.alice_read)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["relations"][0]["direction"], "incoming")

            # DELETE relation
            resp = self._json_req("DELETE", f"/api/v1/materials/{m1.pk}/relations/{rel_id}/", token=self.alice_write)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(MaterialRelation.objects.filter(pk=rel_id).exists())

            # BibTeX import: dry_run + real import + duplicate warning + shim check
            Journal.objects.create(name="Nature", abbreviation="Nat.", is_active=True)
            existing_pub, _ = _make_material(
                title="Existing Study",
                uploaded_by=self.alice,
                groups=[self.group_a],
                record_type=Material.RecordType.PUBLICATION,
            )
            PublicationMetadata.objects.create(material=existing_pub, doi="10.1000/dup")
            bib_text = """
@article{dup2025,
  title = {Existing Study},
  author = {Alice},
  journal = {Nature},
  year = {2025},
  doi = {10.1000/dup}
}
@article{fresh2026,
  title = {Novel Agent Systems},
  author = {Alice and Bob},
  journal = {Nat.},
  year = {2026},
  doi = {10.1000/novel}
}
"""
            resp = self._json_req(
                "POST",
                "/api/v1/publications/import-bib/",
                {"bibtex": bib_text, "group_ids": [self.group_a.pk], "dry_run": True},
                token=self.alice_write,
            )
            self.assertEqual(resp.status_code, 200)
            dry_bib = resp.json()
            self.assertTrue(dry_bib["dry_run"])
            self.assertEqual(dry_bib["total_count"], 2)
            self.assertEqual(dry_bib["duplicate_count"], 1)
            self.assertTrue(dry_bib["entries"][0]["has_duplicate"])
            self.assertFalse(dry_bib["entries"][1]["has_duplicate"])
            self.assertEqual(dry_bib["entries"][1]["journal_name"], "Nature")

            with patch(
                "library.views._save_publication", wraps=__import__("library.views").views._save_publication
            ) as pub_shim:
                resp = self._json_req(
                    "POST",
                    "/api/v1/publications/import-bib/",
                    {"bibtex": bib_text, "group_ids": [self.group_a.pk], "dry_run": False, "skip_duplicates": True},
                    token=self.alice_write,
                )
            self.assertEqual(resp.status_code, 201)
            pub_shim.assert_called_once()
            imp = resp.json()
            self.assertEqual(imp["imported_count"], 1)
            self.assertEqual(imp["skipped_count"], 1)
            self.assertTrue(
                AuditLog.objects.filter(
                    actor=self.alice,
                    action="publication.import_bib",
                    object_id=str(imp["created_material_ids"][0]),
                    details__source="agent_api",
                ).exists()
            )


class SoftDeleteRestoreAndNoPurgeTests(AgentAPIWriteTestBase):
    def test_material_and_folder_soft_delete_restore_and_no_hard_purge(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            sub = Folder.objects.create(group=self.group_a, parent=self.folder_a, name="Sub", created_by=self.alice)
            mat, _ = _make_material(
                title="SoftDeleteTarget",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=sub,
            )

            # Write-only token cannot delete -> 403
            self._assert_error(
                self._json_req("DELETE", f"/api/v1/materials/{mat.pk}/", token=self.alice_write),
                403,
                "SCOPE_INSUFFICIENT",
            )

            # Delete ignores ?purge=1 and soft-deletes
            resp = self._json_req("DELETE", f"/api/v1/materials/{mat.pk}/?purge=1", token=self.alice_full)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["restore_url"], f"/api/v1/materials/{mat.pk}/restore/")
            mat.refresh_from_db()
            self.assertIsNotNone(mat.deleted_at)

            # Now soft-delete parent folder (root)
            resp = self._json_req("DELETE", f"/api/v1/folders/{self.folder_a.pk}/", token=self.alice_full)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["deleted_folders_count"], 2)

            # Cannot restore material while parent folder is deleted -> 400
            resp = self._json_req("POST", f"/api/v1/materials/{mat.pk}/restore/", token=self.alice_full)
            err_body = self._assert_error(resp, 400, "VALIDATION_ERROR")
            self.assertEqual(err_body["error"]["details"]["reason"], "parent_folder_deleted")

            # Cannot restore non-root folder in batch -> 400
            resp = self._json_req("POST", f"/api/v1/folders/{sub.pk}/restore/", token=self.alice_full)
            self._assert_error(resp, 400, "VALIDATION_ERROR")

            # Restore batch root folder
            resp = self._json_req("POST", f"/api/v1/folders/{self.folder_a.pk}/restore/", token=self.alice_full)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["restored_folders_count"], 2)
            self.assertTrue(
                AuditLog.objects.filter(
                    actor=self.alice,
                    action="folder.restore",
                    object_id=str(self.folder_a.pk),
                    details__source="agent_api",
                ).exists()
            )

            # Group manager (alice) CANNOT delete folder containing cross-unmanaged-group material -> 403
            bob_cross_mat, _ = _make_material(
                title="BobCrossGroup",
                uploaded_by=self.bob,
                groups=[self.group_a, self.group_b],
                folder=sub,
            )
            resp = self._json_req("DELETE", f"/api/v1/folders/{sub.pk}/", token=self.alice_full)
            self._assert_error(resp, 403, "PERMISSION_DENIED")

            # Remove unmanaged group_b so bob_mat stays solely inside alice's managed group_a:
            # group manager (alice) CAN delete folder containing member's same-group material and restore it!
            bob_cross_mat.groups.remove(self.group_b)
            resp = self._json_req("DELETE", f"/api/v1/folders/{sub.pk}/", token=self.alice_full)
            self.assertEqual(resp.status_code, 200)
            sub.refresh_from_db()
            self.assertIsNotNone(sub.deleted_at)
            resp = self._json_req("POST", f"/api/v1/folders/{sub.pk}/restore/", token=self.alice_full)
            self.assertEqual(resp.status_code, 200)
            sub.refresh_from_db()
            self.assertIsNone(sub.deleted_at)

            # Now restore individually deleted material
            resp = self._json_req("POST", f"/api/v1/materials/{mat.pk}/restore/", token=self.alice_full)
            self.assertEqual(resp.status_code, 200)
            mat.refresh_from_db()
            self.assertIsNone(mat.deleted_at)

            # Hard Purge routes MUST NOT exist anywhere in /api/v1/
            for purge_path in (
                "/api/v1/recycle-bin/",
                "/api/v1/recycle-bin/batch/",
                f"/api/v1/materials/{mat.pk}/purge/",
                f"/api/v1/folders/{self.folder_a.pk}/purge/",
            ):
                resp = self._json_req("POST", purge_path, {}, token=self.staff_full)
                self._assert_error(resp, 404, "NOT_FOUND")


class OpenAPIParityTests(AgentAPIWriteTestBase):
    def test_openapi_endpoint_matches_live_url_patterns_and_has_no_purge(self):
        # Requires auth
        self._assert_error(self.client.get("/api/v1/openapi.json"), 401, "AUTH_INVALID")

        resp = self.client.get("/api/v1/openapi.json", **self._auth(self.alice_read))
        self.assertEqual(resp.status_code, 200)
        schema = resp.json()
        self.assertEqual(schema["openapi"], "3.1.0")
        self.assertIn("bearerAuth", schema["components"]["securitySchemes"])
        self.assertIn("ErrorEnvelope", schema["components"]["schemas"])

        # Verify 1-to-1 parity with live urlpatterns
        expected_pairs = set()
        for pattern in api_urlpatterns:
            agent_methods = getattr(pattern.callback, "_agent_methods", None)
            if not agent_methods:
                continue
            for method, required_scope in agent_methods.items():
                expected_pairs.add((pattern.name, method, required_scope))

        self.assertEqual(len(expected_pairs), len(OPERATION_SPECS))
        emitted_ops = set()
        for path_str, methods_dict in schema["paths"].items():
            self.assertNotIn("purge", path_str.lower())
            for method_lower, op_spec in methods_dict.items():
                op_id = op_spec["operationId"]
                method_upper = method_lower.upper()
                route_name = op_id[: -(len(method_lower) + 1)]
                emitted_ops.add((route_name, method_upper, op_spec["x-required-scope"]))

        self.assertEqual(emitted_ops, expected_pairs)
        self.assertEqual(schema, build_openapi_schema())

    def test_openapi_query_parameters_match_live_handlers(self):
        resp = self.client.get("/api/v1/openapi.json", **self._auth(self.alice_read))
        self.assertEqual(resp.status_code, 200)
        paths = resp.json()["paths"]

        mat_params = {p["name"] for p in paths["/api/v1/materials/"]["get"]["parameters"] if p["in"] == "query"}
        for expected_param in (
            "q",
            "group",
            "folder",
            "recursive",
            "category",
            "collection",
            "uploader",
            "tag",
            "tags",
            "record_type",
            "type",
            "year",
            "after",
            "before",
            "document_after",
            "document_before",
            "author",
            "journal",
            "volume",
            "issue",
            "doi",
            "starred",
            "sort",
            "page",
            "page_size",
            "fields",
        ):
            self.assertIn(expected_param, mat_params)
        for stale_param in ("group_id", "folder_id", "category_id", "collection_id"):
            self.assertNotIn(stale_param, mat_params)

        pub_params = {p["name"] for p in paths["/api/v1/publications/"]["get"]["parameters"] if p["in"] == "query"}
        self.assertIn("group", pub_params)
        self.assertNotIn("group_id", pub_params)

        recent_params = {
            p["name"] for p in paths["/api/v1/workspace/recent/"]["get"]["parameters"] if p["in"] == "query"
        }
        self.assertIn("limit", recent_params)

        # Using OpenAPI-advertised parameter names on live handlers enforces 404 concealment and filtering
        self._assert_error(
            self.client.get(f"/api/v1/materials/?group={self.group_b.pk}", **self._auth(self.alice_read)),
            404,
            "NOT_FOUND",
        )
        self._assert_error(
            self.client.get(f"/api/v1/publications/?group={self.group_b.pk}", **self._auth(self.alice_read)),
            404,
            "NOT_FOUND",
        )

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat_a, _ = _make_material(
                title="Filtered Alpha",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
                category=self.cat1,
                collections=[self.col_a],
            )
            ok_resp = self.client.get(
                f"/api/v1/materials/?group={self.group_a.pk}&folder={self.folder_a.pk}"
                f"&category={self.cat1.pk}&collection={self.col_a.pk}",
                **self._auth(self.alice_read),
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual([item["id"] for item in ok_resp.json()["items"]], [mat_a.pk])


class RegressionHardeningTests(AgentAPIWriteTestBase):
    def test_non_member_can_publish_to_public_group_with_confirm_public_and_guards_hold(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            # Bob is manager/member of group_b, NOT a member of public_group
            pub_folder = Folder.objects.create(group=self.public_group, name="PublicDir", created_by=self.alice)
            bob_unfoldered, _ = _make_material(
                title="Bob Private Unfoldered",
                uploaded_by=self.bob,
                groups=[self.group_b],
                folder=None,
                record_type=Material.RecordType.PUBLICATION,
            )

            # 1. Non-member folder creation in public_group still returns 403 PERMISSION_DENIED
            folder_resp = self._json_req(
                "POST",
                f"/api/v1/projects/{self.public_group.pk}/folders/",
                {"name": "BobPublicFolderDenied"},
                token=self.bob_full,
            )
            self._assert_error(folder_resp, 403, "PERMISSION_DENIED")

            # 2. PATCH /api/v1/materials/<id>/ adding public_group requires confirm_public=True, then succeeds
            resp = self._json_req(
                "PATCH",
                f"/api/v1/materials/{bob_unfoldered.pk}/",
                {
                    "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                    "group_ids": [self.group_b.pk, self.public_group.pk],
                },
                token=self.bob_full,
            )
            self._assert_error(resp, 400, "VALIDATION_ERROR")
            self.assertEqual(resp.json()["error"]["details"]["reason"], "public_exposure_confirmation_required")
            bob_unfoldered.refresh_from_db()
            self.assertEqual(list(bob_unfoldered.groups.values_list("pk", flat=True)), [self.group_b.pk])

            # 3. batch-organize moving folder=None private-only item into pub_folder is still a cross-project
            # move for non-staff Bob -> 403 PERMISSION_DENIED
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {
                            "material_id": bob_unfoldered.pk,
                            "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                        }
                    ],
                    "operations": {"folder_id": pub_folder.pk},
                    "authorization_confirmed": True,
                },
                token=self.bob_full,
            )
            self._assert_error(resp, 403, "PERMISSION_DENIED")

            # 4. batch-organize add_group_ids / set_group_ids adding public_group:
            # dry_run reports public_exposure_confirmation_required=True; live without confirm_public -> 400
            for op in (
                {"add_group_ids": [self.public_group.pk]},
                {"set_group_ids": [self.group_b.pk, self.public_group.pk]},
            ):
                dry_resp = self._json_req(
                    "POST",
                    "/api/v1/materials/batch-organize/",
                    {
                        "items": [
                            {
                                "material_id": bob_unfoldered.pk,
                                "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                            }
                        ],
                        "operations": op,
                        "dry_run": True,
                    },
                    token=self.bob_full,
                )
                self.assertEqual(dry_resp.status_code, 200)
                self.assertTrue(dry_resp.json()["public_exposure_confirmation_required"])

                live_resp = self._json_req(
                    "POST",
                    "/api/v1/materials/batch-organize/",
                    {
                        "items": [
                            {
                                "material_id": bob_unfoldered.pk,
                                "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                            }
                        ],
                        "operations": op,
                        "dry_run": False,
                    },
                    token=self.bob_full,
                )
                self._assert_error(live_resp, 400, "VALIDATION_ERROR")
                self.assertEqual(
                    live_resp.json()["error"]["details"]["reason"], "public_exposure_confirmation_required"
                )

            # Live batch-organize WITH confirm_public=True succeeds (200)
            with self.captureOnCommitCallbacks(execute=True):
                ok_batch = self._json_req(
                    "POST",
                    "/api/v1/materials/batch-organize/",
                    {
                        "items": [
                            {
                                "material_id": bob_unfoldered.pk,
                                "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                            }
                        ],
                        "operations": {"add_group_ids": [self.public_group.pk]},
                        "confirm_public": True,
                    },
                    token=self.bob_full,
                )
            self.assertEqual(ok_batch.status_code, 200)
            bob_unfoldered.refresh_from_db()
            self.assertEqual(
                set(bob_unfoldered.groups.values_list("pk", flat=True)),
                {self.group_b.pk, self.public_group.pk},
            )

            # Now that bob_unfoldered already belongs to public_group, non-member Bob CAN move it into pub_folder
            with self.captureOnCommitCallbacks(execute=True):
                move_pub_resp = self._json_req(
                    "POST",
                    "/api/v1/materials/batch-organize/",
                    {
                        "items": [
                            {
                                "material_id": bob_unfoldered.pk,
                                "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                            }
                        ],
                        "operations": {"folder_id": pub_folder.pk},
                    },
                    token=self.bob_full,
                )
            self.assertEqual(move_pub_resp.status_code, 200)
            bob_unfoldered.refresh_from_db()
            self.assertEqual(bob_unfoldered.folder_id, pub_folder.pk)

            # 5. Inaccessible private group in add_group_ids still returns 404
            private_c = ArchiveGroup.objects.create(name="Secret Charlie", is_public=False)
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {
                            "material_id": bob_unfoldered.pk,
                            "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                        }
                    ],
                    "operations": {"add_group_ids": [private_c.pk]},
                },
                token=self.bob_full,
            )
            self._assert_error(resp, 404, "NOT_FOUND")

            # 6. Out-of-scope PAT conceals public_group as 404 NOT_FOUND (R1.4)
            _, bob_group_b_only = PersonalAccessToken.create_token(
                user=self.bob,
                name="BobGroupBScoped",
                scopes=["read", "write"],
                allowed_groups=[self.group_b],
            )
            scoped_upload = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "file": SimpleUploadedFile("scoped-denied.txt", b"denied"),
                    "group_ids": str(self.public_group.pk),
                },
                **self._auth(bob_group_b_only),
            )
            self._assert_error(scoped_upload, 404, "NOT_FOUND")

            # 7. Material already belonging to public_group can still be updated by its authorized uploader
            bob_already_pub, _ = _make_material(
                title="Already Public",
                uploaded_by=self.bob,
                groups=[self.group_b, self.public_group],
                folder=self.folder_b,
            )
            resp = self._json_req(
                "PATCH",
                f"/api/v1/materials/{bob_already_pub.pk}/",
                {
                    "expected_updated_at": _version_token(bob_already_pub.updated_at),
                    "title": "Already Public Updated",
                    "group_ids": [self.group_b.pk, self.public_group.pk],
                },
                token=self.bob_full,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["title"], "Already Public Updated")

    def test_batch_organize_folder_none_cross_group_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            # Bob is a member of group_a AND manager/member of group_b
            bob_unfoldered, _ = _make_material(
                title="Bob GroupB Unfoldered",
                uploaded_by=self.bob,
                groups=[self.group_b],
                folder=None,
                record_type=Material.RecordType.PUBLICATION,
            )

            # Non-staff Bob CANNOT move folder=None group_b item into group_a folder_a -> 403
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {
                            "material_id": bob_unfoldered.pk,
                            "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                        }
                    ],
                    "operations": {"folder_id": self.folder_a.pk},
                    "authorization_confirmed": True,
                },
                token=self.bob_full,
            )
            self._assert_error(resp, 403, "PERMISSION_DENIED")

            # Staff WITHOUT authorization_confirmed -> 400 VALIDATION_ERROR
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {
                            "material_id": bob_unfoldered.pk,
                            "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                        }
                    ],
                    "operations": {"folder_id": self.folder_a.pk},
                },
                token=self.staff_full,
            )
            err = self._assert_error(resp, 400, "VALIDATION_ERROR")
            self.assertEqual(err["error"]["details"]["reason"], "authorization_confirmation_required")

            # Non-staff Bob CAN move folder=None group_b item into same-group folder_b
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {
                            "material_id": bob_unfoldered.pk,
                            "expected_updated_at": _version_token(bob_unfoldered.updated_at),
                        }
                    ],
                    "operations": {"folder_id": self.folder_b.pk},
                },
                token=self.bob_full,
            )
            self.assertEqual(resp.status_code, 200)
            bob_unfoldered.refresh_from_db()
            self.assertEqual(bob_unfoldered.folder_id, self.folder_b.pk)

            # Staff WITH authorization_confirmed CAN move another folder=None group_b item into folder_a
            bob_unfoldered_2, _ = _make_material(
                title="Bob GroupB Unfoldered 2",
                uploaded_by=self.bob,
                groups=[self.group_b],
                folder=None,
                record_type=Material.RecordType.PUBLICATION,
            )
            resp = self._json_req(
                "POST",
                "/api/v1/materials/batch-organize/",
                {
                    "items": [
                        {
                            "material_id": bob_unfoldered_2.pk,
                            "expected_updated_at": _version_token(bob_unfoldered_2.updated_at),
                        }
                    ],
                    "operations": {"folder_id": self.folder_a.pk},
                    "authorization_confirmed": True,
                },
                token=self.staff_full,
            )
            self.assertEqual(resp.status_code, 200)
            bob_unfoldered_2.refresh_from_db()
            self.assertEqual(bob_unfoldered_2.folder_id, self.folder_a.pk)
            self.assertIn(self.group_a.pk, list(bob_unfoldered_2.groups.values_list("pk", flat=True)))

    def test_upload_rejects_combined_folder_path_over_2048_in_dry_run_and_live(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(MEDIA_ROOT=Path(tmpdir), DEV_SYNC_FILE_PROCESSING=True),
        ):
            # Build 13 nested folders whose combined path length is exactly 2048: 12 * 158 + 152 + 12 slashes = 2048
            # Let's compute exact lengths: 12 folders of 159 chars + 1 folder of 128 chars + 12 '/' = 1908 + 128 + 12 = 2048
            parent = None
            for idx in range(12):
                parent = Folder.objects.create(
                    group=self.group_a,
                    parent=parent,
                    name=f"{chr(65 + idx)}" * 159,
                    created_by=self.alice,
                )
            deep_2048 = Folder.objects.create(
                group=self.group_a,
                parent=parent,
                name="M" * 128,
                created_by=self.alice,
            )
            folder_count_before = Folder.objects.count()

            for dry in ("true", "false"):
                resp = self.client.post(
                    "/api/v1/materials/upload/",
                    {
                        "file": SimpleUploadedFile("deep.txt", b"payload"),
                        "folder_id": str(deep_2048.pk),
                        "relative_paths": json.dumps(["Z" * 100 + "/deep.txt"]),
                        "dry_run": dry,
                    },
                    **self._auth(self.alice_write),
                )
                err = self._assert_error(resp, 400, "VALIDATION_ERROR")
                self.assertEqual(err["error"]["details"]["field"], "relative_paths")
                self.assertEqual(err["error"]["details"]["path_length"], 2149)
            self.assertEqual(Folder.objects.count(), folder_count_before)

            # Uploading directly into the 2048-char folder without creating subfolders succeeds
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(
                    "/api/v1/materials/upload/",
                    {
                        "file": SimpleUploadedFile("direct.txt", b"payload-direct"),
                        "folder_id": str(deep_2048.pk),
                        "relative_paths": json.dumps(["direct.txt"]),
                    },
                    **self._auth(self.alice_write),
                )
            self.assertEqual(resp.status_code, 201)

    def test_cross_group_folder_move_bumps_descendant_version_token(self):
        parent = Folder.objects.create(group=self.group_a, name="CGParent", created_by=self.alice)
        child = Folder.objects.create(group=self.group_a, parent=parent, name="CGChild", created_by=self.alice)
        old_dt = timezone.now() - timedelta(hours=1)
        Folder.objects.filter(pk=child.pk).update(updated_at=old_dt)
        child.refresh_from_db()
        old_token = _version_token(child.updated_at)

        resp = self._json_req(
            "PATCH",
            f"/api/v1/folders/{parent.pk}/",
            {
                "expected_updated_at": _version_token(parent.updated_at),
                "parent_id": self.folder_b.pk,
                "authorization_confirmed": True,
            },
            token=self.staff_full,
        )
        self.assertEqual(resp.status_code, 200)
        child.refresh_from_db()
        self.assertEqual(child.group_id, self.group_b.pk)
        new_token = _version_token(child.updated_at)
        self.assertNotEqual(new_token, old_token)

        # Old version_token for child is now rejected with 409 CONFLICT_OPTIMISTIC_LOCK
        stale_resp = self._json_req(
            "PATCH",
            f"/api/v1/folders/{child.pk}/",
            {"expected_updated_at": old_token, "description": "stale"},
            token=self.staff_full,
        )
        self._assert_error(stale_resp, 409, "CONFLICT_OPTIMISTIC_LOCK")

    def test_multipart_import_bib_rejects_null_bytes(self):
        resp = self.client.post(
            "/api/v1/publications/import-bib/",
            {
                "bib_file": SimpleUploadedFile("bad.bib", b"@article{k, title={Null\x00Byte}}"),
                "group_ids": str(self.group_a.pk),
            },
            **self._auth(self.alice_write),
        )
        err = self._assert_error(resp, 400, "VALIDATION_ERROR")
        self.assertEqual(err["error"]["details"]["reason"], "null_byte")

        resp = self.client.post(
            "/api/v1/publications/import-bib/",
            {
                "bibtex": "@article{k, title={Null\x00Post}}",
                "group_ids": str(self.group_a.pk),
            },
            **self._auth(self.alice_write),
        )
        err = self._assert_error(resp, 400, "VALIDATION_ERROR")
        self.assertEqual(err["error"]["details"]["reason"], "null_byte")

    def test_concurrent_target_folder_group_shift_returns_409(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat, _ = _make_material(
                title="TOCTOU Mat",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
            )
            sub_a = Folder.objects.create(
                group=self.group_a, parent=self.folder_a, name="SubShift", created_by=self.alice
            )
            # Simulate concurrent group shift between preview read and select_for_update lock
            stale_preview = Folder.objects.select_related("group").get(pk=sub_a.pk)
            Folder.objects.filter(pk=sub_a.pk).update(group=self.group_b)
            with patch("library.api.views_write.visible_folders") as mock_vf:
                mock_vf.return_value.filter.return_value.first.return_value = stale_preview
                resp = self._json_req(
                    "POST",
                    "/api/v1/materials/batch-organize/",
                    {
                        "items": [{"material_id": mat.pk, "expected_updated_at": _version_token(mat.updated_at)}],
                        "operations": {"folder_id": sub_a.pk},
                        "authorization_confirmed": True,
                    },
                    token=self.staff_full,
                )
            err = self._assert_error(resp, 409, "CONFLICT_OPTIMISTIC_LOCK")
            self.assertEqual(err["error"]["details"]["reason"], "target_folder_group_changed")

    def test_multipart_parser_limits_and_malformed_body_return_json_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat, _ = _make_material(
                title="Parser Limit Target",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
            )
            expected_tok = _version_token(mat.updated_at)

            for debug_mode in (False, True):
                with self.subTest(debug=debug_mode), override_settings(DEBUG=debug_mode):
                    with override_settings(DATA_UPLOAD_MAX_NUMBER_FILES=2):
                        resp_files = self.client.post(
                            "/api/v1/materials/upload/",
                            {
                                "group_ids": str(self.group_a.pk),
                                "files": [
                                    SimpleUploadedFile("a.txt", b"a"),
                                    SimpleUploadedFile("b.txt", b"b"),
                                    SimpleUploadedFile("c.txt", b"c"),
                                ],
                            },
                            **self._auth(self.alice_write),
                        )
                        err_files = self._assert_error(resp_files, 413, "PAYLOAD_TOO_LARGE")
                        self.assertEqual(err_files["error"]["details"]["reason"], "too_many_files")

                    with override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=2):
                        resp_fields = self.client.post(
                            "/api/v1/materials/upload/",
                            {
                                "group_ids": str(self.group_a.pk),
                                "title": "Field1",
                                "description": "Field2",
                                "tags": "Field3",
                                "files": SimpleUploadedFile("f.txt", b"f"),
                            },
                            **self._auth(self.alice_write),
                        )
                        err_fields = self._assert_error(resp_fields, 413, "PAYLOAD_TOO_LARGE")
                        self.assertEqual(err_fields["error"]["details"]["reason"], "too_many_fields")

                    with override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=50):
                        resp_big_upload = self.client.post(
                            "/api/v1/materials/upload/",
                            {
                                "group_ids": str(self.group_a.pk),
                                "title": "T" * 300,
                                "files": SimpleUploadedFile("small.txt", b"ok"),
                            },
                            **self._auth(self.alice_write),
                        )
                        err_big = self._assert_error(resp_big_upload, 413, "PAYLOAD_TOO_LARGE")
                        self.assertEqual(err_big["error"]["details"]["reason"], "request_data_too_big")

                        resp_big_replace = self.client.post(
                            f"/api/v1/materials/{mat.pk}/replace/",
                            {
                                "expected_updated_at": expected_tok,
                                "extra_pad": "P" * 300,
                                "file": SimpleUploadedFile("rep.txt", b"rep"),
                            },
                            **self._auth(self.alice_write),
                        )
                        self._assert_error(resp_big_replace, 413, "PAYLOAD_TOO_LARGE")

                        resp_big_bib = self.client.post(
                            "/api/v1/publications/import-bib/",
                            {
                                "group_ids": str(self.group_a.pk),
                                "bibtex": "@article{k, title={" + ("X" * 300) + "}}",
                            },
                            **self._auth(self.alice_write),
                        )
                        self._assert_error(resp_big_bib, 413, "PAYLOAD_TOO_LARGE")

                    for endpoint in (
                        "/api/v1/materials/upload/",
                        f"/api/v1/materials/{mat.pk}/replace/",
                        "/api/v1/publications/import-bib/",
                    ):
                        resp_bad_mp = self.client.post(
                            endpoint,
                            data=b"--not-a-valid-boundary-body",
                            content_type="multipart/form-data; boundary=",
                            **self._auth(self.alice_write),
                        )
                        err_mp = self._assert_error(resp_bad_mp, 400, "VALIDATION_ERROR")
                        self.assertEqual(err_mp["error"]["details"]["reason"], "invalid_multipart")

    def test_multipart_upload_and_replace_reject_null_bytes(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat, _ = _make_material(
                title="Null Guard Target",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
            )
            before_count = Material.objects.count()

            cases = [
                (
                    "title_literal",
                    {
                        "group_ids": str(self.group_a.pk),
                        "title": "Bad\x00Title",
                        "files": SimpleUploadedFile("ok.txt", b"ok-payload"),
                    },
                    "title",
                ),
                (
                    "description_literal",
                    {
                        "group_ids": str(self.group_a.pk),
                        "description": "Bad\x00Desc",
                        "files": SimpleUploadedFile("ok.txt", b"ok-payload"),
                    },
                    "description",
                ),
                (
                    "tags_literal",
                    {
                        "group_ids": str(self.group_a.pk),
                        "tags": "good,bad\x00tag",
                        "files": SimpleUploadedFile("ok.txt", b"ok-payload"),
                    },
                    "tags",
                ),
                (
                    "metadata_nested_unicode_escape",
                    {
                        "group_ids": str(self.group_a.pk),
                        "metadata": json.dumps({"nested": {"list": ["ok", "bad\x00nested"]}}),
                        "files": SimpleUploadedFile("ok.txt", b"ok-payload"),
                    },
                    "metadata",
                ),
                (
                    "relative_paths_unicode_escape",
                    {
                        "group_ids": str(self.group_a.pk),
                        "relative_paths": json.dumps(["sub\x00dir/ok.txt"]),
                        "files": SimpleUploadedFile("ok.txt", b"ok-payload"),
                    },
                    "relative_paths",
                ),
            ]
            for label, form_data, expected_field in cases:
                with self.subTest(case=label):
                    resp = self.client.post(
                        "/api/v1/materials/upload/",
                        form_data,
                        **self._auth(self.alice_write),
                    )
                    err = self._assert_error(resp, 400, "VALIDATION_ERROR")
                    self.assertEqual(err["error"]["details"]["reason"], "null_byte")
                    self.assertEqual(err["error"]["details"]["field"], expected_field)

            self.assertEqual(Material.objects.count(), before_count)

            resp_replace = self.client.post(
                f"/api/v1/materials/{mat.pk}/replace/",
                {
                    "expected_updated_at": f"{_version_token(mat.updated_at)}\x00",
                    "file": SimpleUploadedFile("rep.txt", b"rep-payload"),
                },
                **self._auth(self.alice_write),
            )
            err_rep = self._assert_error(resp_replace, 400, "VALIDATION_ERROR")
            self.assertEqual(err_rep["error"]["details"]["reason"], "null_byte")
            self.assertEqual(err_rep["error"]["details"]["field"], "expected_updated_at")

    def test_non_empty_multipart_on_json_endpoints_and_raw_post_data_exception_return_400(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat, _ = _make_material(
                title="Multipart JSON Target",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
            )
            sub_fld = Folder.objects.create(
                group=self.group_a,
                parent=self.folder_a,
                name="DeletedSub",
                created_by=self.alice,
                deleted_at=timezone.now(),
                deletion_batch=uuid.uuid4(),
            )
            deleted_mat, _ = _make_material(
                title="Deleted Mat Restore Target",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
            )
            deleted_mat.deleted_at = timezone.now()
            deleted_mat.save(update_fields=["deleted_at"])

            for debug_mode in (False, True):
                with self.subTest(debug=debug_mode), override_settings(DEBUG=debug_mode):
                    # 1) required=False endpoints with empty multipart succeed (200), non-empty multipart -> 400 VALIDATION_ERROR (never 500)
                    resp_star_empty_mp = self.client.post(
                        f"/api/v1/materials/{mat.pk}/star/",
                        data={},
                        **self._auth(self.alice_full),
                    )
                    self.assertEqual(resp_star_empty_mp.status_code, 200)
                    self.assertTrue(resp_star_empty_mp.json()["starred"])

                    for label, endpoint, payload in (
                        ("star_field", f"/api/v1/materials/{mat.pk}/star/", {"foo": "bar"}),
                        (
                            "star_file",
                            f"/api/v1/materials/{mat.pk}/star/",
                            {"file": SimpleUploadedFile("note.txt", b"hello")},
                        ),
                        ("folder_restore_field", f"/api/v1/folders/{sub_fld.pk}/restore/", {"foo": "bar"}),
                    ):
                        with self.subTest(endpoint=label):
                            resp = self.client.post(endpoint, payload, **self._auth(self.alice_full))
                            err = self._assert_error(resp, 400, "VALIDATION_ERROR")
                            self.assertEqual(err["error"]["details"]["reason"], "invalid_content_type")

                    resp_delete_mp = self.client.generic(
                        "DELETE",
                        f"/api/v1/materials/{mat.pk}/",
                        encode_multipart(BOUNDARY, {"foo": "bar"}),
                        content_type=MULTIPART_CONTENT,
                        **self._auth(self.alice_full),
                    )
                    err_delete_mp = self._assert_error(resp_delete_mp, 400, "VALIDATION_ERROR")
                    self.assertEqual(err_delete_mp["error"]["details"]["reason"], "invalid_content_type")

                    # Material restore ignores body and succeeds cleanly without RawPostDataException
                    resp_mat_restore = self.client.post(
                        f"/api/v1/materials/{deleted_mat.pk}/restore/",
                        {"foo": "bar"},
                        **self._auth(self.alice_full),
                    )
                    self.assertEqual(resp_mat_restore.status_code, 200)
                    deleted_mat.deleted_at = timezone.now()
                    deleted_mat.save(update_fields=["deleted_at"])

                    # 2) required=True endpoints with non-empty multipart -> 400 VALIDATION_ERROR (never 500)
                    for method, endpoint, payload in (
                        ("post", "/api/v1/materials/check-hash/", {"hashes": "abc"}),
                        ("post", "/api/v1/materials/batch-organize/", {"items": "[]"}),
                    ):
                        with self.subTest(method=method, endpoint=endpoint):
                            resp = getattr(self.client, method)(endpoint, payload, **self._auth(self.alice_write))
                            err = self._assert_error(resp, 400, "VALIDATION_ERROR")
                            self.assertEqual(err["error"]["details"]["reason"], "invalid_content_type")

                    resp_patch_mp = self.client.patch(
                        f"/api/v1/materials/{mat.pk}/",
                        data=encode_multipart(BOUNDARY, {"title": "New"}),
                        content_type=MULTIPART_CONTENT,
                        **self._auth(self.alice_write),
                    )
                    err_patch_mp = self._assert_error(resp_patch_mp, 400, "VALIDATION_ERROR")
                    self.assertEqual(err_patch_mp["error"]["details"]["reason"], "invalid_content_type")

                    # 3) Direct RawPostDataException handling in parse_json_body and AgentAPIMiddleware
                    rf = RequestFactory()
                    consumed_req = rf.post(f"/api/v1/materials/{mat.pk}/star/", data={"foo": "bar"})
                    _ = consumed_req.POST
                    consumed_req.content_type = "application/json"
                    parsed, parse_err = parse_json_body(consumed_req, required=True)
                    self.assertIsNone(parsed)
                    self.assertEqual(parse_err.status_code, 400)
                    self.assertEqual(json.loads(parse_err.content)["error"]["code"], "VALIDATION_ERROR")
                    self.assertEqual(json.loads(parse_err.content)["error"]["details"]["reason"], "invalid_body")

                    def _raise_raw_post(_req):
                        raise RawPostDataException("You cannot access body after reading from request's data stream")

                    mw = AgentAPIMiddleware(_raise_raw_post)
                    mw_resp = mw(rf.post(f"/api/v1/materials/{mat.pk}/star/", data={"foo": "bar"}))
                    self.assertEqual(mw_resp.status_code, 400)
                    mw_body = json.loads(mw_resp.content)
                    self.assertEqual(mw_body["error"]["code"], "VALIDATION_ERROR")
                    self.assertEqual(mw_body["error"]["details"]["reason"], "invalid_body")

    def test_patch_material_journal_id_update_and_clear_without_journal_name(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            j1 = Journal.objects.create(name="Journal One", abbreviation="J1", is_active=True)
            j2 = Journal.objects.create(name="Journal Two", abbreviation="J2", is_active=True)
            mat, _ = _make_material(
                title="Journal Sync Paper",
                uploaded_by=self.alice,
                groups=[self.group_a],
                folder=self.folder_a,
                record_type=Material.RecordType.PUBLICATION,
            )
            PublicationMetadata.objects.create(
                material=mat,
                authors="Alice",
                publication_year=2025,
                journal=j1,
                journal_name=j1.name,
            )

            # Switch journal_id from J1 to J2 without supplying journal_name
            resp_switch = self._json_req(
                "PATCH",
                f"/api/v1/materials/{mat.pk}/",
                {
                    "expected_updated_at": _version_token(mat.updated_at),
                    "publication": {"journal_id": j2.pk},
                },
                token=self.alice_write,
            )
            self.assertEqual(resp_switch.status_code, 200)
            body_switch = resp_switch.json()
            self.assertEqual(body_switch["publication"]["journal_id"], j2.pk)
            self.assertEqual(body_switch["publication"]["journal_name"], "Journal Two")
            self.assertIn("Journal Two", body_switch["citations"]["bibtex"])
            self.assertNotIn("Journal One", body_switch["citations"]["bibtex"])
            self.assertIn("Journal Two", body_switch["citations"]["gbt7714"])
            self.assertIn("Journal Two", body_switch["citations"]["apa"])
            mat.publication.refresh_from_db()
            self.assertEqual(mat.publication.journal_id, j2.pk)
            self.assertEqual(mat.publication.journal_name, "Journal Two")

            # Clear journal_id to null without supplying journal_name
            resp_clear = self._json_req(
                "PATCH",
                f"/api/v1/materials/{mat.pk}/",
                {
                    "expected_updated_at": body_switch["version_token"],
                    "publication": {"journal_id": None},
                },
                token=self.alice_write,
            )
            self.assertEqual(resp_clear.status_code, 200)
            body_clear = resp_clear.json()
            self.assertIsNone(body_clear["publication"]["journal_id"])
            self.assertEqual(body_clear["publication"]["journal_name"], "")
            self.assertNotIn("journal = {", body_clear["citations"]["bibtex"])
            self.assertNotIn("Journal Two", body_clear["citations"]["gbt7714"])
            self.assertNotIn("Journal Two", body_clear["citations"]["apa"])
            mat.publication.refresh_from_db()
            self.assertIsNone(mat.publication.journal_id)
            self.assertEqual(mat.publication.journal_name, "")

    def test_saved_filter_update_integrity_error_returns_400_validation_error(self):
        sf = SavedFilter.objects.create(
            user=self.alice,
            name="Initial Filter",
            query_string="q=test",
            query_params={"q": "test"},
        )
        with patch.object(SavedFilter, "save", side_effect=IntegrityError("UNIQUE constraint failed")):
            resp = self._json_req(
                "PATCH",
                f"/api/v1/filters/saved/{sf.pk}/",
                {"name": "Colliding Filter", "expected_updated_at": sf.updated_at.isoformat()},
                token=self.alice_write,
            )
        body = self._assert_error(resp, 400, "VALIDATION_ERROR")
        self.assertEqual(body["error"]["details"]["field"], "name")

    def test_saved_filter_patch_requires_expected_updated_at(self):
        sf = SavedFilter.objects.create(
            user=self.alice,
            name="Lock Filter",
            query_string="q=lock",
            query_params={"q": "lock"},
        )
        err_body = self._assert_error(
            self._json_req(
                "PATCH",
                f"/api/v1/filters/saved/{sf.pk}/",
                {"name": "Updated Without Lock"},
                token=self.alice_write,
            ),
            409,
            "CONFLICT_OPTIMISTIC_LOCK",
        )
        self.assertEqual(err_body["error"]["details"]["reason"], "missing_expected_updated_at")
        sf.refresh_from_db()
        self.assertEqual(sf.name, "Lock Filter")
