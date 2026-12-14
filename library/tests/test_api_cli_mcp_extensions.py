import ast
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from openpyxl import load_workbook

from library.api.openapi import OPERATION_SPECS, build_openapi_schema
from library.api.urls import urlpatterns as api_urlpatterns
from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    FolderTemplate,
    GroupMembership,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)
from library.views._helpers import _version_token

User = get_user_model()
CLI_PATH = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"
MCP_PATH = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_mcp.py"


def _load_script_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _create_user(
    username: str,
    *,
    is_staff: bool = False,
    is_superuser: bool = False,
    security_role: str = UserAccountState.SecurityRole.STANDARD,
):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(
        user=user,
        must_change_password=False,
        security_role=security_role,
    )
    return user


class ResearchGovernanceApiParityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(
            MEDIA_ROOT=self.tmp_dir.name,
            MEILI_ENABLED=False,
            DEV_SYNC_FILE_PROCESSING=True,
        )
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.staff = _create_user("p5_staff", is_staff=True)
        self.manager = _create_user("p5_manager")
        self.contributor = _create_user("p5_contrib")
        self.viewer = _create_user("p5_viewer")
        self.outsider = _create_user("p5_outsider")
        self.auditor = _create_user(
            "p5_auditor",
            is_staff=True,
            security_role=UserAccountState.SecurityRole.AUDITOR,
        )
        self.ops_admin = _create_user(
            "p5_ops",
            is_staff=True,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )

        self.group = ArchiveGroup.objects.create(name="P5 Research Lab", is_public=False)
        self.other_group = ArchiveGroup.objects.create(name="P5 Other Lab", is_public=False)

        GroupMembership.objects.create(user=self.manager, group=self.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.contributor, group=self.group, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.viewer, group=self.group, role=GroupMembership.Role.VIEWER)
        GroupMembership.objects.create(user=self.auditor, group=self.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.ops_admin, group=self.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.manager, group=self.other_group, role=GroupMembership.Role.MANAGER)

        self.folder = Folder.objects.create(name="Papers", group=self.group, created_by=self.manager)
        self.locked_folder = Folder.objects.create(
            name="Locked",
            group=self.group,
            created_by=self.manager,
            is_locked=True,
        )

        _, self.staff_rw = PersonalAccessToken.create_token(user=self.staff, name="staff_rw", scopes=["read", "write"])
        _, self.mgr_rw = PersonalAccessToken.create_token(user=self.manager, name="mgr_rw", scopes=["read", "write"])
        _, self.contrib_rw = PersonalAccessToken.create_token(
            user=self.contributor, name="contrib_rw", scopes=["read", "write"]
        )
        _, self.viewer_rw = PersonalAccessToken.create_token(
            user=self.viewer, name="viewer_rw", scopes=["read", "write"]
        )
        _, self.outsider_rw = PersonalAccessToken.create_token(
            user=self.outsider, name="outsider_rw", scopes=["read", "write"]
        )
        _, self.auditor_rw = PersonalAccessToken.create_token(
            user=self.auditor, name="auditor_rw", scopes=["read", "write"]
        )
        _, self.ops_rw = PersonalAccessToken.create_token(user=self.ops_admin, name="ops_rw", scopes=["read", "write"])

    @staticmethod
    def _auth(raw_token: str) -> dict:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}

    def _make_material(
        self,
        *,
        title: str,
        group: ArchiveGroup | None = None,
        folder: Folder | None = None,
        uploader=None,
        record_type: str = Material.RecordType.PUBLICATION,
        filename: str = "paper.pdf",
        content: bytes = b"%PDF-1.4\n%sample\n",
        extension: str = ".pdf",
        content_type: str = "application/pdf",
        with_file: bool = True,
        suggested_metadata: dict | None = None,
        lifecycle_status: str = Material.LifecycleStatus.DRAFT,
    ) -> tuple[Material, MaterialVersion | None]:
        owner = uploader or self.contributor
        grp = group or self.group
        mat = Material.objects.create(
            title=title,
            folder=folder,
            uploaded_by=owner,
            record_type=record_type,
            lifecycle_status=lifecycle_status,
        )
        mat.groups.add(grp)
        ver = None
        if with_file:
            ver = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_file=SimpleUploadedFile(filename, content, content_type=content_type),
                original_name=filename,
                extension=extension,
                content_type=content_type,
                file_size=len(content),
                sha256="a" * 64,
                status=MaterialVersion.Status.READY,
                created_by=owner,
                suggested_metadata=suggested_metadata or {},
            )
            mat.current_version = ver
            mat.save(update_fields=["current_version"])
        return mat, ver

    def test_publications_and_stats_unclassified_unspecified_and_compile_options(self):
        classified_journal = Journal.objects.create(
            name="IEEE Transactions on Evolutionary Computation",
            abbreviation="IEEE TEVC",
            cas_partition="1区",
            is_top=True,
            ccf_rank="A",
        )
        blank_journal = Journal.objects.create(name="Blank Workshop", cas_partition="", ccf_rank="")

        pub_classified, _ = self._make_material(title="Classified Paper")
        PublicationMetadata.objects.create(
            material=pub_classified,
            authors="Alice, Bob",
            author_role=PublicationMetadata.AuthorRole.FIRST,
            publication_year=2025,
            journal=classified_journal,
            journal_name=classified_journal.name,
            doi="10.1109/TEVC.2025.1",
        )

        pub_unclassified, _ = self._make_material(title="Unclassified Paper")
        PublicationMetadata.objects.create(
            material=pub_unclassified,
            authors="Carol",
            author_role="",
            publication_year=2025,
            journal=blank_journal,
            journal_name="Blank Workshop",
        )
        MaterialAnnotation.objects.create(
            material=pub_unclassified, author=self.contributor, body="Key experimental note"
        )

        pub_other, _ = self._make_material(
            title="Other Group Unclassified", group=self.other_group, uploader=self.manager
        )
        PublicationMetadata.objects.create(material=pub_other, authors="Dave", author_role="", publication_year=2025)

        r_cas = self.client.get(
            "/api/v1/publications/?cas_partition=unclassified",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_cas.status_code, 200)
        self.assertEqual([item["id"] for item in r_cas.json()["items"]], [pub_unclassified.pk])

        r_ccf = self.client.get(
            "/api/v1/publications/?ccf_rank=unclassified",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_ccf.status_code, 200)
        self.assertEqual([item["id"] for item in r_ccf.json()["items"]], [pub_unclassified.pk])

        r_role = self.client.get(
            "/api/v1/publications/?author_role=unspecified",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_role.status_code, 200)
        self.assertEqual([item["id"] for item in r_role.json()["items"]], [pub_unclassified.pk])

        r_stats = self.client.get(
            f"/api/v1/stats/research/?group={self.group.pk}",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_stats.status_code, 200)
        stats_data = r_stats.json()
        self.assertTrue(stats_data["ok"])
        self.assertTrue(
            any(row["key"] == "unclassified" and row["count"] == 1 for row in stats_data["cas_distribution"])
        )
        self.assertTrue(
            any(row["key"] == "unclassified" and row["count"] == 1 for row in stats_data["ccf_distribution"])
        )
        self.assertTrue(
            any(row["key"] == "unspecified" and row["count"] == 1 for row in stats_data["author_role_summary"])
        )

        # Configurable compile endpoint (remains direct ZIP stream)
        r_comp = self.client.get(
            f"/api/v1/publications/compile/?ids={pub_unclassified.pk}&bundle_title=Custom+Annual+Bundle"
            "&include_pdfs=false&include_notes=true&include_stats_sheet=false&format=gbt7714",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_comp.status_code, 200)
        self.assertEqual(r_comp["Content-Type"], "application/zip")
        zip_bytes = b"".join(r_comp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = set(zf.namelist())
            self.assertIn("REPORT.md", names)
            self.assertIn("NOTES.md", names)
            self.assertIn("summary.xlsx", names)
            self.assertIn("citations_gbt7714.txt", names)
            self.assertFalse(any(n.startswith("attachments/") for n in names))
            self.assertIn("# Custom Annual Bundle", zf.read("REPORT.md").decode("utf-8"))
            self.assertIn("Key experimental note", zf.read("NOTES.md").decode("utf-8"))
            wb = load_workbook(io.BytesIO(zf.read("summary.xlsx")))
            self.assertEqual(wb.sheetnames, ["成果明细"])

        # Backward-compatible default compile endpoint & format=md still work
        r_comp_default = self.client.get(
            f"/api/v1/publications/compile/?ids={pub_classified.pk}",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_comp_default.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_comp_default.streaming_content))) as zf:
            names = set(zf.namelist())
            self.assertIn("REPORT.md", names)
            self.assertNotIn("NOTES.md", names)
            self.assertTrue(any(n.startswith("attachments/") for n in names))
            wb = load_workbook(io.BytesIO(zf.read("summary.xlsx")))
            self.assertEqual(wb.sheetnames, ["成果明细", "统计汇总"])

        r_comp_md = self.client.get(
            f"/api/v1/publications/compile/?group={self.group.pk}&format=md",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_comp_md.status_code, 200)
        self.assertEqual(r_comp_md["Content-Type"], "application/zip")
        self.assertEqual(
            self.client.get(
                f"/api/v1/publications/compile/?group={self.group.pk}&format=bogus_fmt",
                **self._auth(self.contrib_rw),
            ).status_code,
            400,
        )

    def test_suggested_metadata_queue_and_review_acl_sod_lock_409_and_fill_blanks(self):
        mat, ver = self._make_material(
            title="paper.pdf",
            folder=self.folder,
            suggested_metadata={
                "source": "doi",
                "title": "Suggested Full Paper Title",
                "author": "Alice Smith, Bob Lee",
                "doi": "10.1000/p5-test",
                "year": "2024",
                "journal_name": "IEEE Transactions on Evolutionary Computation",
            },
        )
        PublicationMetadata.objects.create(material=mat, authors="Existing Manual Author")

        mat_locked, _ = self._make_material(
            title="locked.pdf",
            folder=self.locked_folder,
            suggested_metadata={"source": "pdf", "title": "Locked Suggested Title"},
        )
        mat_other, _ = self._make_material(
            title="other.pdf",
            group=self.other_group,
            uploader=self.manager,
            suggested_metadata={"source": "pdf", "title": "Other Group Suggested Title"},
        )

        # SoD: auditor & ops_admin blocked with 403 on GET & POST
        for tok in (self.auditor_rw, self.ops_rw):
            self.assertEqual(
                self.client.get("/api/v1/materials/suggested-metadata/", **self._auth(tok)).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    "/api/v1/materials/suggested-metadata/review/",
                    data=json.dumps({"action": "accept", "material_id": mat.pk}),
                    content_type="application/json",
                    **self._auth(tok),
                ).status_code,
                403,
            )

        # Contributor lists only editable materials in their accessible group (not locked_folder, not other_group)
        r_list = self.client.get("/api/v1/materials/suggested-metadata/", **self._auth(self.contrib_rw))
        self.assertEqual(r_list.status_code, 200)
        listed_ids = [item["material_id"] for item in r_list.json()["items"]]
        self.assertEqual(listed_ids, [mat.pk])
        blank_fields = {f["key"]: f for f in r_list.json()["items"][0]["blank_fields"]}
        existing_fields = {f["key"]: f for f in r_list.json()["items"][0]["existing_fields"]}
        self.assertIn("title", blank_fields)
        self.assertEqual(blank_fields["title"]["suggested_value"], "Suggested Full Paper Title")
        self.assertIn("doi", blank_fields)
        self.assertNotIn("author", blank_fields)  # already populated manually
        self.assertIn("author", existing_fields)
        self.assertEqual(existing_fields["author"]["suggested_value"], "Alice Smith, Bob Lee")
        self.assertEqual(existing_fields["author"]["current_value"], "Existing Manual Author")

        # Outsider gets 404; viewer gets 403; contributor on locked folder gets 403
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_id": mat_other.pk}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_id": mat.pk}),
                content_type="application/json",
                **self._auth(self.viewer_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_id": mat_locked.pk}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )

        # Stale optimistic lock -> 409
        r_409 = self.client.post(
            "/api/v1/materials/suggested-metadata/review/",
            data=json.dumps(
                {
                    "action": "accept",
                    "material_id": mat.pk,
                    "expected_updated_at": "1",
                }
            ),
            content_type="application/json",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_409.status_code, 409)
        self.assertEqual(r_409.json()["error"]["code"], "CONFLICT_OPTIMISTIC_LOCK")

        # Valid accept (fill-blanks-only) succeeds and preserves Existing Manual Author
        r_accept = self.client.post(
            "/api/v1/materials/suggested-metadata/review/",
            data=json.dumps(
                {
                    "action": "accept",
                    "material_id": mat.pk,
                    "expected_updated_at": _version_token(mat.updated_at),
                }
            ),
            content_type="application/json",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_accept.status_code, 200)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "Suggested Full Paper Title")
        self.assertEqual(mat.publication.authors, "Existing Manual Author")
        self.assertEqual(mat.publication.doi, "10.1000/p5-test")
        self.assertTrue(AuditLog.objects.filter(action="material.metadata.adopt", object_id=str(mat.pk)).exists())

        # Dismiss on another material marks queue_dismissed=True
        mat_dismiss, ver_dismiss = self._make_material(
            title="dismiss.pdf",
            folder=self.folder,
            suggested_metadata={"source": "pdf", "title": "Dismiss Title"},
        )
        r_dismiss = self.client.post(
            "/api/v1/materials/suggested-metadata/review/",
            data=json.dumps({"action": "dismiss", "material_ids": [mat_dismiss.pk]}),
            content_type="application/json",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_dismiss.status_code, 200)
        ver_dismiss.refresh_from_db()
        self.assertTrue(ver_dismiss.suggested_metadata.get("queue_dismissed"))
        self.assertTrue(
            AuditLog.objects.filter(
                action="material.suggested_metadata.dismiss", object_id=str(mat_dismiss.pk)
            ).exists()
        )

    def test_material_reextract_endpoint_acl_400_409_503_and_202(self):
        pdf_mat, pdf_ver = self._make_material(title="Scan PDF", folder=self.folder)
        txt_mat, _ = self._make_material(
            title="Plain Text",
            folder=self.folder,
            filename="notes.txt",
            content=b"hello",
            extension=".txt",
            content_type="text/plain",
        )
        locked_pdf, _ = self._make_material(title="Locked PDF", folder=self.locked_folder)
        other_pdf, _ = self._make_material(title="Other PDF", group=self.other_group, uploader=self.manager)

        self.assertEqual(
            self.client.post(f"/api/v1/materials/{other_pdf.pk}/reextract/", **self._auth(self.contrib_rw)).status_code,
            404,
        )
        for tok in (self.auditor_rw, self.ops_rw, self.viewer_rw):
            self.assertEqual(
                self.client.post(f"/api/v1/materials/{pdf_mat.pk}/reextract/", **self._auth(tok)).status_code,
                403,
            )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{locked_pdf.pk}/reextract/", **self._auth(self.contrib_rw)
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/materials/{txt_mat.pk}/reextract/", **self._auth(self.contrib_rw)).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{pdf_mat.pk}/reextract/",
                data=json.dumps({"expected_updated_at": "1"}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            409,
        )

        # RQ backpressure -> 503
        with (
            override_settings(DEV_SYNC_FILE_PROCESSING=False, RQ_MAX_QUEUE_DEPTH=5),
            mock.patch("library.views._helpers._rq_queue_depth", return_value=5),
        ):
            r_503 = self.client.post(
                f"/api/v1/materials/{pdf_mat.pk}/reextract/",
                **self._auth(self.contrib_rw),
            )
            self.assertEqual(r_503.status_code, 503)
            self.assertEqual(r_503.json()["error"]["code"], "SERVICE_UNAVAILABLE")

        # Valid reextract -> 202 + force=True, force_ocr=True + extraction_meta + AuditLog
        with (
            mock.patch("library.views._helpers._enqueue_processing") as mock_enq,
            self.captureOnCommitCallbacks(execute=True),
        ):
            r_202 = self.client.post(
                f"/api/v1/materials/{pdf_mat.pk}/reextract/",
                data=json.dumps({"expected_updated_at": _version_token(pdf_mat.updated_at)}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            )
        self.assertEqual(r_202.status_code, 202)
        body = r_202.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["force"])
        self.assertTrue(body["force_ocr"])
        self.assertIn("extraction_meta", body)
        mock_enq.assert_called_once_with(pdf_ver.pk, force=True, force_ocr=True)
        self.assertTrue(
            AuditLog.objects.filter(action="material.processing.reextract", object_id=str(pdf_mat.pk)).exists()
        )

    def test_batch_organize_review_fields_and_bulk_metadata_atomic_rollback(self):
        m1, _ = self._make_material(title="Review Item 1", folder=self.folder, uploader=self.manager)
        m2, _ = self._make_material(title="Review Item 2", folder=self.folder, uploader=self.manager)

        r_rev = self.client.post(
            "/api/v1/materials/batch-organize/",
            data=json.dumps(
                {
                    "items": [
                        {"material_id": m1.pk, "expected_updated_at": _version_token(m1.updated_at)},
                        {"material_id": m2.pk, "expected_updated_at": _version_token(m2.updated_at)},
                    ],
                    "operations": {
                        "lifecycle_status": "in_review",
                        "assigned_reviewer": self.manager.username,
                        "due_date": "2027-01-15",
                        "due_note": "Check methodology",
                    },
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_rev.status_code, 200)
        m1.refresh_from_db()
        m2.refresh_from_db()
        self.assertEqual(m1.lifecycle_status, Material.LifecycleStatus.IN_REVIEW)
        self.assertEqual(m1.assigned_reviewer_id, self.manager.pk)
        self.assertEqual(m1.due_date.isoformat(), "2027-01-15")
        self.assertEqual(m1.due_note, "Check methodology")

        # Clear review fields via batch-organize
        r_clear = self.client.post(
            "/api/v1/materials/batch-organize/",
            data=json.dumps(
                {
                    "items": [
                        {"material_id": m1.pk, "expected_updated_at": _version_token(m1.updated_at)},
                    ],
                    "operations": {
                        "clear_assigned_reviewer": True,
                        "clear_due_date": True,
                        "clear_due_note": True,
                    },
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_clear.status_code, 200)
        m1.refresh_from_db()
        self.assertIsNone(m1.assigned_reviewer_id)
        self.assertIsNone(m1.due_date)
        self.assertEqual(m1.due_note, "")

        # bulk-metadata atomic=True rolls back ALL rows when row 2 has validation error
        r_atomic = self.client.post(
            "/api/v1/materials/bulk-metadata/",
            data=json.dumps(
                {
                    "dry_run": False,
                    "atomic": True,
                    "rows": [
                        {
                            "material_id": m1.pk,
                            "expected_updated_at": _version_token(m1.updated_at),
                            "title": "Should Roll Back Title",
                            "assigned_reviewer": self.manager.username,
                        },
                        {
                            "material_id": m2.pk,
                            "expected_updated_at": _version_token(m2.updated_at),
                            "due_date": "not-a-valid-date",
                        },
                    ],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_atomic.status_code, 400)
        details = r_atomic.json()["error"]["details"]
        self.assertTrue(details["rolled_back"])
        self.assertEqual(details["updated_count"], 0)
        m1.refresh_from_db()
        self.assertEqual(m1.title, "Review Item 1")

    def test_group_apply_and_backfill_template_endpoints_and_openapi_alignment(self):
        tpl = FolderTemplate.objects.create(
            name="Grant Deliverables",
            structure_json=[
                {"name": "01_Proposal", "required": True},
                {"name": "02_Dataset", "required": True},
            ],
            created_by=self.staff,
            is_active=True,
        )
        existing_f = Folder.objects.create(name="01_Proposal", group=self.group, created_by=self.manager)

        # SoD & ACL checks
        self.assertEqual(
            self.client.post(
                f"/api/v1/groups/{self.group.pk}/backfill-template/",
                data=json.dumps({"template_id": tpl.pk}),
                content_type="application/json",
                **self._auth(self.auditor_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/groups/{self.group.pk}/backfill-template/",
                data=json.dumps({"template_id": tpl.pk}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/groups/{self.group.pk}/backfill-template/",
                data=json.dumps({"template_id": tpl.pk}),
                content_type="application/json",
                **self._auth(self.outsider_rw),
            ).status_code,
            404,
        )

        # dry_run preview via /api/v1/projects/<id>/apply-template/
        r_prev = self.client.post(
            f"/api/v1/projects/{self.group.pk}/apply-template/",
            data=json.dumps({"template_id": tpl.pk, "dry_run": True}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_prev.status_code, 200)
        self.assertTrue(r_prev.json()["dry_run"])
        self.assertEqual(r_prev.json()["matched_count"], 1)
        self.assertEqual(r_prev.json()["missing_count"], 1)

        # Backfill via /api/v1/groups/<id>/backfill-template/ binds existing folder & creates missing required folder
        r_backfill = self.client.post(
            f"/api/v1/groups/{self.group.pk}/backfill-template/",
            data=json.dumps({"template_id": tpl.pk}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_backfill.status_code, 200)
        b_data = r_backfill.json()
        self.assertEqual(b_data["created_count"], 1)
        self.assertEqual(b_data["reused_count"], 1)
        existing_f.refresh_from_db()
        self.assertEqual(existing_f.template_id, tpl.pk)
        self.assertTrue(Folder.objects.filter(group=self.group, name="02_Dataset", template=tpl).exists())
        self.assertTrue(AuditLog.objects.filter(action="folder.template.backfill").exists())

        # OpenAPI 100% alignment with live urlpatterns & HealthReadyResponse redis_cache
        schema = build_openapi_schema()
        expected_pairs = set()
        for pattern in api_urlpatterns:
            agent_methods = getattr(pattern.callback, "_agent_methods", None)
            if not agent_methods:
                continue
            for method, required_scope in agent_methods.items():
                expected_pairs.add((pattern.name, method, required_scope))
        self.assertEqual(len(expected_pairs), len(OPERATION_SPECS))

        emitted_ops = set()
        for _path_str, methods_dict in schema["paths"].items():
            for method_lower, op_spec in methods_dict.items():
                op_id = op_spec["operationId"]
                route_name = op_id[: -(len(method_lower) + 1)]
                emitted_ops.add((route_name, method_lower.upper(), op_spec["x-required-scope"]))
        self.assertEqual(emitted_ops, expected_pairs)

        for expected_path in (
            "/api/v1/journals/",
            "/api/v1/journals/sync/",
            "/api/v1/journals/merge/",
            "/api/v1/journals/io/",
            "/api/v1/materials/suggested-metadata/",
            "/api/v1/materials/suggested-metadata/review/",
            "/api/v1/materials/{material_id}/reextract/",
            "/api/v1/projects/{group_id}/backfill-template/",
            "/api/v1/groups/{group_id}/apply-template/",
            "/api/v1/groups/{group_id}/backfill-template/",
        ):
            self.assertIn(expected_path, schema["paths"], expected_path)

        compile_params = {p["name"] for p in schema["paths"]["/api/v1/publications/compile/"]["get"]["parameters"]}
        self.assertTrue(
            {"bundle_title", "include_pdfs", "include_notes", "include_stats_sheet"}.issubset(compile_params)
        )
        health_schema = schema["components"]["schemas"]["HealthReadyResponse"]
        self.assertNotIn("ok", health_schema["properties"])
        self.assertEqual(health_schema["properties"]["status"]["enum"], ["ok", "error"])
        health_props = health_schema["properties"]["checks"]["properties"]
        self.assertIn("redis_cache", health_props)
        self.assertIn("media_root", health_props)
        self.assertNotIn("storage", health_props)

        # Assert exact key parity between live GET /health/ready JSON and OpenAPI HealthReadyResponse
        r_health = self.client.get("/health/ready")
        self.assertIn(r_health.status_code, (200, 503))
        health_json = r_health.json()
        self.assertEqual(set(health_json.keys()), set(health_schema["properties"].keys()))
        self.assertIn(health_json["status"], health_schema["properties"]["status"]["enum"])
        self.assertEqual(set(health_json["checks"].keys()), set(health_props.keys()))
        for check_name, check_payload in health_json["checks"].items():
            schema_check_props = health_props[check_name]["properties"]
            self.assertTrue(
                set(check_payload.keys()).issubset(set(schema_check_props.keys())),
                f"{check_name} keys {set(check_payload.keys())} not in {set(schema_check_props.keys())}",
            )
            if "status" in schema_check_props and "enum" in schema_check_props["status"]:
                self.assertIn(check_payload["status"], schema_check_props["status"]["enum"])

        # Verify redis_cache healthy shape also conforms to HealthReadyResponse.checks.redis_cache
        with mock.patch(
            "library.views.system._collect_cache_redis_status",
            return_value={
                "configured": True,
                "backend": "redis",
                "ok": True,
                "status": "ok",
                "shared_with_rq": True,
                "used_bytes": 1024,
                "max_bytes": 4096,
                "usage_ratio": 0.25,
            },
        ):
            r_health_redis = self.client.get("/health/ready")
            rc_payload = r_health_redis.json()["checks"]["redis_cache"]
            rc_props = set(health_props["redis_cache"]["properties"].keys())
            self.assertEqual(set(rc_payload.keys()), rc_props)

    def test_journals_read_and_write_edge_branches(self):
        j_active = Journal.objects.create(
            name="P5 IEEE Access",
            abbreviation="IEEE Access",
            cas_partition="3区",
            is_top=False,
            ccf_rank="B",
            issn="2169-3536",
            is_active=True,
        )
        j_unclassified = Journal.objects.create(
            name="P5 Unclassified Journal",
            cas_partition="",
            ccf_rank="",
            is_active=True,
        )
        j_inactive = Journal.objects.create(
            name="P5 Inactive Journal",
            cas_partition="1区",
            is_top=True,
            ccf_rank="A",
            is_active=False,
        )
        pub_mat, _ = self._make_material(title="P5 Journal Link Pub", folder=self.folder)
        PublicationMetadata.objects.create(material=pub_mat, journal=j_active, authors="Alice", publication_year=2024)

        # Read list filter branches & validation errors
        r_all_staff = self.client.get(
            "/api/v1/journals/?include_inactive=true&q=P5",
            **self._auth(self.staff_rw),
        )
        self.assertEqual(r_all_staff.status_code, 200)
        self.assertGreaterEqual(len(r_all_staff.json()["items"]), 3)

        self.assertEqual(
            self.client.get(
                "/api/v1/journals/?filter=unclassified&cas_partition=unclassified&ccf_rank=unclassified&is_top=false",
                **self._auth(self.contrib_rw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/v1/journals/?cas_partition=Q3&ccf_rank=B", **self._auth(self.contrib_rw)).status_code,
            200,
        )
        for bad_q in (
            "include_inactive=maybe",
            "filter=bogus",
            "cas_partition=Q9",
            "ccf_rank=Z",
            "is_top=nope",
        ):
            self.assertEqual(
                self.client.get(f"/api/v1/journals/?{bad_q}", **self._auth(self.contrib_rw)).status_code,
                400,
                bad_q,
            )

        # Detail active/inactive visibility & 404
        self.assertEqual(
            self.client.get(f"/api/v1/journals/{j_inactive.pk}/", **self._auth(self.contrib_rw)).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/journals/{j_inactive.pk}/", **self._auth(self.staff_rw)).status_code,
            200,
        )

        # IO export csv, xlsx, template, and invalid format
        self.assertEqual(
            self.client.get("/api/v1/journals/io/?format=template", **self._auth(self.contrib_rw)).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                "/api/v1/journals/io/?format=csv&cas_partition=Q3", **self._auth(self.contrib_rw)
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/v1/journals/io/?format=xlsx", **self._auth(self.contrib_rw)).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/v1/journals/io/?format=xml", **self._auth(self.contrib_rw)).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/v1/journals/io/?format=csv&filter=bad", **self._auth(self.contrib_rw)).status_code,
            400,
        )

        # Write ACL: non-staff denied 403
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/",
                data=json.dumps({"name": "Blocked Journal"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            403,
        )

        # Create validation branches
        for bad_payload in (
            {},
            {"name": j_active.name},
            {"name": "Bad Aliases", "aliases": [123]},
            {"name": "Bad Aliases Type", "aliases": 42},
            {"name": "Bad CAS", "cas_partition": "Q9"},
            {"name": "Top Without CAS", "is_top": True},
            {"name": "Bad CCF", "ccf_rank": "Z"},
            {"name": "Bad IF", "impact_factor": "not-a-num"},
            {"name": "Huge IF", "impact_factor": "1200"},
            {"name": "Bad Abbr", "abbreviation": 123},
            {"name": "Bad ISSN", "issn": 123},
            {"name": "Bad Source", "ranking_source": 123},
            {"name": "Bad Active", "is_active": "maybe"},
        ):
            self.assertEqual(
                self.client.post(
                    "/api/v1/journals/",
                    data=json.dumps(bad_payload),
                    content_type="application/json",
                    **self._auth(self.staff_rw),
                ).status_code,
                400,
                bad_payload,
            )

        r_create = self.client.post(
            "/api/v1/journals/",
            data=json.dumps(
                {
                    "name": "P5 Nature Machine Intelligence",
                    "abbreviation": "Nat Mach Intell",
                    "aliases": "NMI, Nature MI",
                    "cas_partition": "1区Top",
                    "ccf_rank": "A",
                    "impact_factor": "18.8",
                    "issn": "25225839",
                    "ranking_source": "API Test",
                }
            ),
            content_type="application/json",
            **self._auth(self.staff_rw),
        )
        self.assertEqual(r_create.status_code, 201)
        created_id = r_create.json()["journal"]["id"]

        # Update branches + reindex when linked to publication
        self.assertEqual(
            self.client.patch(
                "/api/v1/journals/9999999/",
                data=json.dumps({"name": "Missing"}),
                content_type="application/json",
                **self._auth(self.staff_rw),
            ).status_code,
            404,
        )
        for bad_patch in (
            {"name": ""},
            {"name": j_unclassified.name},
            {"abbreviation": 1},
            {"aliases": [1]},
            {"cas_partition": None, "is_top": True},
            {"ccf_rank": "Q"},
            {"impact_factor": "-1"},
            {"issn": 9},
            {"ranking_source": 9},
            {"is_active": "nope"},
        ):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/journals/{j_active.pk}/",
                    data=json.dumps(bad_patch),
                    content_type="application/json",
                    **self._auth(self.staff_rw),
                ).status_code,
                400,
                bad_patch,
            )
        with mock.patch("library.api.views_write._call_enqueue_index_materials") as mock_idx:
            r_upd = self.client.patch(
                f"/api/v1/journals/{j_active.pk}/",
                data=json.dumps(
                    {
                        "abbreviation": "IEEE Acc.",
                        "aliases": ["IEEE Access Open"],
                        "cas_partition": "2区",
                        "is_top": False,
                        "ccf_rank": "B",
                        "impact_factor": "3.4",
                        "issn": "2169-3536",
                        "ranking_source": "Manual",
                        "is_active": True,
                    }
                ),
                content_type="application/json",
                **self._auth(self.staff_rw),
            )
        self.assertEqual(r_upd.status_code, 200)
        self.assertTrue(mock_idx.called)

        # Delete (soft deactivate) & 404
        self.assertEqual(
            self.client.delete("/api/v1/journals/9999999/", **self._auth(self.staff_rw)).status_code,
            404,
        )
        r_del = self.client.delete(f"/api/v1/journals/{created_id}/", **self._auth(self.staff_rw))
        self.assertEqual(r_del.status_code, 200)
        self.assertFalse(r_del.json()["is_active"])

        # Sync validation & dry_run/apply
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/sync/",
                data=json.dumps({"dry_run": "bad"}),
                content_type="application/json",
                **self._auth(self.staff_rw),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/sync/",
                data=json.dumps(
                    {"dry_run": True, "overwrite": False, "merge_conferences": False, "create_missing": False}
                ),
                content_type="application/json",
                **self._auth(self.staff_rw),
            ).status_code,
            200,
        )

        # Merge validation, 404, and success
        for bad_merge in (
            {"source_ids": [j_unclassified.pk]},
            {"target_id": j_active.pk, "source_ids": []},
            {"target_id": j_active.pk, "source_ids": [j_active.pk]},
        ):
            self.assertEqual(
                self.client.post(
                    "/api/v1/journals/merge/",
                    data=json.dumps(bad_merge),
                    content_type="application/json",
                    **self._auth(self.staff_rw),
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/merge/",
                data=json.dumps({"target_id": 9999999, "source_ids": [j_unclassified.pk]}),
                content_type="application/json",
                **self._auth(self.staff_rw),
            ).status_code,
            404,
        )
        r_merge = self.client.post(
            "/api/v1/journals/merge/",
            data=json.dumps({"target_id": j_active.pk, "source_ids": [j_unclassified.pk]}),
            content_type="application/json",
            **self._auth(self.staff_rw),
        )
        self.assertEqual(r_merge.status_code, 200)

        # IO import: missing file, bad bool, dry_run, commit success, commit error
        self.assertEqual(
            self.client.post("/api/v1/journals/io/", data={}, **self._auth(self.staff_rw)).status_code,
            400,
        )
        csv_file = SimpleUploadedFile(
            "journals.csv",
            "期刊名称,中科院分区,是否Top,CCF等级\nP5 Imported Journal,2区,否,B\n".encode(),
            content_type="text/csv",
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/io/",
                data={"file": csv_file, "dry_run": "bad"},
                **self._auth(self.staff_rw),
            ).status_code,
            400,
        )
        csv_ok = SimpleUploadedFile(
            "journals_ok.csv",
            "期刊名称,中科院分区,是否Top,CCF等级\nP5 Imported Journal,2区,否,B\n".encode(),
            content_type="text/csv",
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/io/",
                data={"file": csv_ok, "dry_run": "false", "overwrite": "true"},
                **self._auth(self.staff_rw),
            ).status_code,
            200,
        )
        csv_bad_row = SimpleUploadedFile(
            "journals_bad.csv",
            "期刊名称,中科院分区,是否Top,CCF等级\nP5 Bad Row,INVALID_CAS,是,Z\n".encode(),
            content_type="text/csv",
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/io/",
                data={"file": csv_bad_row, "dry_run": "false"},
                **self._auth(self.staff_rw),
            ).status_code,
            400,
        )

    def test_suggested_metadata_review_and_reextract_deep_branches(self):
        matched_journal = Journal.objects.create(
            name="P5 Matched Venue",
            cas_partition="1区",
            ccf_rank="A",
            is_active=True,
        )
        pub_mat, _ = self._make_material(
            title="pub_raw.pdf",
            filename="pub_raw.pdf",
            folder=self.folder,
            suggested_metadata={
                "source": "doi",
                "title": "P5 Adopted Publication Title",
                "author": "Alice, Bob",
                "doi": "10.1000/p5-full",
                "arxiv_id": "2401.12345",
                "publication_date": "2024-06-15",
                "journal_name": "P5 Matched Venue",
                "issn": "1234-5679",
                "volume": "12",
                "issue": "3",
                "pages": "10-20",
                "description": "Adopted abstract",
                "keywords": "ai, ml",
            },
        )
        thesis_mat, _ = self._make_material(
            title="thesis.pdf",
            folder=self.folder,
            record_type=Material.RecordType.THESIS,
            suggested_metadata={
                "source": "pdf",
                "author": "Student One",
                "year": "2023",
                "document_date": "2023-05-01",
            },
        )
        proj_mat, _ = self._make_material(
            title="proj.pdf",
            folder=self.folder,
            record_type=Material.RecordType.PROJECT,
            suggested_metadata={"source": "pdf", "year": "2022"},
        )
        gen_mat, _ = self._make_material(
            title="general.pdf",
            folder=self.folder,
            record_type=Material.RecordType.MATERIAL,
            suggested_metadata={
                "source": "pdf",
                "author": "Note Author",
                "doi": "10.1000/gen",
                "year": "2021",
            },
        )
        archived_mat, _ = self._make_material(
            title="archived.pdf",
            folder=self.folder,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
            suggested_metadata={"source": "pdf", "title": "Archived New"},
        )

        # Validation error branches
        for bad_body in (
            {"action": "bogus", "material_id": pub_mat.pk},
            {"action": "accept", "material_id": pub_mat.pk, "fields": [""]},
            {"action": "accept", "material_id": pub_mat.pk, "expected_updated_ats": "not-a-dict"},
            {"action": "accept", "items": []},
            {"action": "accept", "items": ["not-obj"]},
            {"action": "accept", "material_ids": []},
            {"action": "accept"},
        ):
            self.assertEqual(
                self.client.post(
                    "/api/v1/materials/suggested-metadata/review/",
                    data=json.dumps(bad_body),
                    content_type="application/json",
                    **self._auth(self.contrib_rw),
                ).status_code,
                400,
                bad_body,
            )

        # Archived material cannot be reviewed by contributor (403)
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_id": archived_mat.pk}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )

        # Batch conflict / forbidden / not_found rollups
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps(
                    {"action": "accept", "items": [{"material_id": pub_mat.pk, "expected_updated_at": "1"}]}
                ),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_ids": [archived_mat.pk]}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_ids": [9999999]}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            404,
        )

        # Batch accept across pub/thesis/project/general exercises all field adoption paths
        r_batch = self.client.post(
            "/api/v1/materials/suggested-metadata/review/",
            data=json.dumps(
                {
                    "action": "accept",
                    "material_ids": [pub_mat.pk, thesis_mat.pk, proj_mat.pk, gen_mat.pk],
                }
            ),
            content_type="application/json",
            **self._auth(self.contrib_rw),
        )
        self.assertEqual(r_batch.status_code, 200)
        self.assertEqual(r_batch.json()["adopted_count"], 4)
        pub_mat.refresh_from_db()
        self.assertEqual(pub_mat.title, "P5 Adopted Publication Title")
        self.assertEqual(pub_mat.publication.journal_id, matched_journal.pk)
        matched_journal.refresh_from_db()
        self.assertEqual(matched_journal.issn, "1234-5679")

        # Reextract error branches: bad expected_updated_at, no-version, 409 lock
        no_ver_mat, _ = self._make_material(title="NoVer", folder=self.folder, with_file=False)
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{pub_mat.pk}/reextract/",
                data=json.dumps({"expected_updated_at": 123}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{no_ver_mat.pk}/reextract/",
                **self._auth(self.contrib_rw),
            ).status_code,
            400,
        )

    def test_bulk_metadata_atomic_rollback_and_validation_branches(self):
        mat, _ = self._make_material(title="Bulk Target", folder=self.folder)
        unmanaged_grp = ArchiveGroup.objects.create(name="P5 Unmanaged Group", is_public=False)
        GroupMembership.objects.create(user=self.manager, group=unmanaged_grp, role=GroupMembership.Role.CONTRIBUTOR)
        unmanaged_mat, _ = self._make_material(title="Bulk Unmanaged", group=unmanaged_grp, uploader=self.staff)

        # Non-manager contributor denied 403
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/bulk-metadata/",
                data=json.dumps({"rows": [{"material_id": mat.pk, "title": "No"}]}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )

        for bad_payload in (
            {"rows": []},
            {"rows": ["not-dict"]},
            {"rows": [{"material_id": mat.pk}], "atomic": "bad"},
        ):
            self.assertEqual(
                self.client.post(
                    "/api/v1/materials/bulk-metadata/",
                    data=json.dumps(bad_payload),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                400,
            )

        # ACL-only rollback -> 403
        r_acl_rb = self.client.post(
            "/api/v1/materials/bulk-metadata/",
            data=json.dumps(
                {
                    "dry_run": False,
                    "atomic": True,
                    "rows": [
                        {"material_id": mat.pk, "title": "Should Rollback ACL"},
                        {"material_id": unmanaged_mat.pk, "title": "Unmanaged Forbidden"},
                    ],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_acl_rb.status_code, 403)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "Bulk Target")

        # Validation rollback -> 400
        r_val_rb = self.client.post(
            "/api/v1/materials/bulk-metadata/",
            data=json.dumps(
                {
                    "dry_run": False,
                    "atomic": True,
                    "rows": [
                        {"material_id": mat.pk, "title": "Should Rollback Val"},
                        {"material_id": mat.pk, "document_date": "not-a-date"},
                    ],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_val_rb.status_code, 400)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "Bulk Target")

        # Optimistic lock conflict -> 409
        r_conf = self.client.post(
            "/api/v1/materials/bulk-metadata/",
            data=json.dumps(
                {
                    "dry_run": False,
                    "atomic": True,
                    "rows": [{"material_id": mat.pk, "title": "Stale", "expected_updated_at": "1"}],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_conf.status_code, 409)

    def test_project_template_apply_and_backfill_error_and_dry_run_branches(self):
        tpl = FolderTemplate.objects.create(
            name="P5 Branch Template",
            group=self.group,
            structure_json=[{"name": "A_Docs", "children": []}],
            created_by=self.manager,
            is_active=True,
        )

        # Backfill dry_run before any folder is bound -> 400
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/backfill-template/",
                data=json.dumps({"dry_run": True}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )

        # 404 group / template / parent_folder & 403 permission
        self.assertEqual(
            self.client.post(
                "/api/v1/projects/9999999/apply-template/",
                data=json.dumps({"template_id": tpl.pk}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/apply-template/",
                data=json.dumps({"template_id": 9999999}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/apply-template/",
                data=json.dumps({"template_id": tpl.pk, "parent_folder_id": 9999999}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/apply-template/",
                data=json.dumps({"template_id": tpl.pk, "dry_run": True}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/apply-template/",
                data=json.dumps({"template_id": tpl.pk, "dry_run": "invalid"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )

        # Backfill 404/403/dry_run=True with explicit template & parent_folder
        self.assertEqual(
            self.client.post(
                "/api/v1/groups/9999999/backfill-template/",
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/groups/{self.group.pk}/backfill-template/",
                data=json.dumps({"template_id": 9999999}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/groups/{self.group.pk}/backfill-template/",
                data=json.dumps({"template_id": tpl.pk, "parent_folder_id": 9999999}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/groups/{self.group.pk}/backfill-template/",
                data=json.dumps({"template_id": tpl.pk}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        r_bf_dry = self.client.post(
            f"/api/v1/groups/{self.group.pk}/backfill-template/",
            data=json.dumps({"template_id": tpl.pk, "parent_folder_id": self.folder.pk, "dry_run": True}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_bf_dry.status_code, 200)
        self.assertTrue(r_bf_dry.json()["dry_run"])

        # Commit backfill via /groups/{id}/backfill-template/ under parent_folder
        r_bf_commit = self.client.post(
            f"/api/v1/groups/{self.group.pk}/backfill-template/",
            data=json.dumps({"template_id": tpl.pk, "parent_folder_id": self.folder.pk}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_bf_commit.status_code, 200)
        self.assertEqual(r_bf_commit.json()["created_count"], 1)
        self.assertTrue(Folder.objects.filter(group=self.group, parent=self.folder, name="A_Docs").exists())

    def test_api_groups_publications_and_journals_extra_branches(self):
        # 1) /api/v1/publications/ and /api/v1/publications/compile/ filter & validation branches
        j_pub = Journal.objects.create(name="P5 Pub API Journal", cas_partition="1区", ccf_rank="A")
        p_mat, _ = self._make_material(title="P5 API Filter Pub", folder=self.folder)
        PublicationMetadata.objects.create(
            material=p_mat,
            authors="Alice API",
            journal=j_pub,
            publication_year=2025,
            author_role="",
        )
        p_mat.lifecycle_status = Material.LifecycleStatus.APPROVED
        p_mat.save(update_fields=["lifecycle_status"])

        for bad_q in ("author_role=bad_role", "year_from=2026&year_to=2020"):
            self.assertEqual(
                self.client.get(f"/api/v1/publications/?{bad_q}", **self._auth(self.mgr_rw)).status_code,
                400,
                bad_q,
            )
        for bad_compile_q in (
            "author_role=bad_role",
            "status=bad_status",
            "starred=maybe",
            "has_file=maybe",
            "year_from=2026&year_to=2020",
        ):
            self.assertEqual(
                self.client.get(
                    f"/api/v1/publications/compile/?{bad_compile_q}", **self._auth(self.mgr_rw)
                ).status_code,
                400,
                bad_compile_q,
            )

        r_pub_ok = self.client.get(
            "/api/v1/publications/",
            {
                "group": str(self.group.pk),
                "author": "Alice API",
                "author_role": "unspecified",
                "journal": "P5 Pub API Journal",
                "cas_partition": "1区",
                "ccf_rank": "A",
                "year_from": "2024",
                "year_to": "2026",
                "starred": "false",
                "has_file": "true",
                "status": "ready",
                "q": "Filter Pub",
            },
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_pub_ok.status_code, 200)
        self.assertGreaterEqual(len(r_pub_ok.json()["items"]), 1)

        r_comp_ok = self.client.get(
            "/api/v1/publications/compile/",
            {
                "group": str(self.group.pk),
                "q": "Filter Pub",
                "format": "ieee",
                "include_pdfs": "false",
                "include_notes": "true",
                "include_stats_sheet": "false",
                "starred": "false",
                "has_file": "true",
                "status": "ready",
            },
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_comp_ok.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_comp_ok.streaming_content))) as zf:
            self.assertIn("NOTES.md", zf.namelist())
            self.assertFalse(any(n.startswith("attachments/") for n in zf.namelist()))

        # 2) /api/v1/projects/<id>/memberships/, settings/, transfer-ownership/ validation & mutation branches
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/memberships/",
                data=json.dumps({"username": self.outsider.username, "role": "bad_role"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/memberships/",
                data=json.dumps({"username": self.outsider.username, "role": "viewer"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/projects/{self.group.pk}/memberships/{self.outsider.pk}/",
                data=json.dumps({"role": "contributor"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/projects/{self.group.pk}/memberships/{self.outsider.pk}/",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/projects/{self.group.pk}/memberships/?username=missing_nobody",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )

        # Project settings validation & success
        for bad_set in (
            {"is_public": "bad"},
            {"allow_public_write": "bad"},
            {"description": 123},
            {"description": "x" * 501},
        ):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/projects/{self.group.pk}/settings/",
                    data=json.dumps(bad_set),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                400,
            )
        r_set_ok = self.client.patch(
            f"/api/v1/projects/{self.group.pk}/settings/",
            data=json.dumps({"description": "Updated P5 group description"}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_set_ok.status_code, 200)
        self.assertEqual(r_set_ok.json()["description"], "Updated P5 group description")

        # Transfer ownership error & success
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/transfer-ownership/",
                data=json.dumps({"from_username": self.contributor.username, "to_username": self.manager.username}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        r_xfer = self.client.post(
            f"/api/v1/projects/{self.group.pk}/transfer-ownership/",
            data=json.dumps(
                {
                    "from_username": self.contributor.username,
                    "to_username": self.manager.username,
                    "material_ids": [p_mat.pk],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_xfer.status_code, 200)

        # 3) /api/v1/journals/sync/ & /api/v1/journals/io/ validation & commit branches
        for bad_sync in (
            {"dry_run": "bad"},
            {"overwrite": "bad"},
            {"merge_conferences": "bad"},
            {"create_missing": "bad"},
        ):
            self.assertEqual(
                self.client.post(
                    "/api/v1/journals/sync/",
                    data=json.dumps(bad_sync),
                    content_type="application/json",
                    **self._auth(self.staff_rw),
                ).status_code,
                400,
            )
        r_sync_dry = self.client.post(
            "/api/v1/journals/sync/",
            data=json.dumps({"dry_run": True, "overwrite": False, "merge_conferences": True, "create_missing": False}),
            content_type="application/json",
            **self._auth(self.staff_rw),
        )
        self.assertEqual(r_sync_dry.status_code, 200)
        self.assertIn("duplicate_groups", r_sync_dry.json())

        csv_upload = SimpleUploadedFile(
            "api_journals.csv",
            b"name,abbreviation,cas_partition,is_top,ccf_rank,impact_factor,issn\nP5 API CSV J,P5CJ,1\xe5\x8c\xba,true,A,8.1,2222-3333\n",
            content_type="text/csv",
        )
        r_io_commit = self.client.post(
            "/api/v1/journals/io/",
            {"dry_run": "false", "overwrite": "true", "file": csv_upload},
            **self._auth(self.staff_rw),
        )
        self.assertEqual(r_io_commit.status_code, 200)
        self.assertEqual(r_io_commit.json()["created_count"], 1)

    def test_api_folders_and_materials_core_extra_branches(self):
        from django.contrib.auth import get_user_model

        from library.models import (
            Folder,
            GroupMembership,
            Material,
            MaterialCategory,
            PersonalAccessToken,
            UserAccountState,
        )

        User = get_user_model()
        auditor_u = User.objects.create_user(username="p5_extra_aud", password="x")
        UserAccountState.objects.create(user=auditor_u, security_role="auditor", must_change_password=False)
        GroupMembership.objects.create(user=auditor_u, group=self.group, role="viewer")
        _, aud_tok = PersonalAccessToken.create_token(user=auditor_u, name="p5-aud", scopes=["read", "write", "delete"])
        _, mgr_del = PersonalAccessToken.create_token(
            user=self.manager, name="p5-mgr-del", scopes=["read", "write", "delete"]
        )

        # Folder creation validation branches
        for bad_payload in (
            {"name": 123},
            {"name": ""},
            {"name": "Valid F", "description": 123},
            {"name": "Valid F", "description": "x" * 501},
            {"name": "Valid F", "parent_id": "bad"},
            {"name": "Valid F", "parent_id": 9999999},
        ):
            self.assertIn(
                self.client.post(
                    f"/api/v1/projects/{self.group.pk}/folders/",
                    data=json.dumps(bad_payload),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                {400, 404},
            )

        locked_parent = Folder.objects.create(
            group=self.group,
            name="P5 Locked Parent",
            created_by=self.manager,
            is_locked=True,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/folders/",
                data=json.dumps({"name": "Under Locked", "parent_id": locked_parent.pk}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        r_f_ok = self.client.post(
            f"/api/v1/projects/{self.group.pk}/folders/",
            data=json.dumps({"name": "P5 Subfolder", "description": "Sub desc", "parent_id": locked_parent.pk}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_f_ok.status_code, 201)
        f_id = r_f_ok.json()["id"]
        # Duplicate name in same parent -> 400
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/folders/",
                data=json.dumps({"name": "P5 Subfolder", "parent_id": locked_parent.pk}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )

        # Folder PATCH validation & update branches
        self.assertEqual(
            self.client.patch(
                "/api/v1/folders/9999999/",
                data=json.dumps({"name": "Nope"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/folders/{f_id}/",
                data=json.dumps({"name": "Denied"}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        for bad_patch, expected_code in (
            ({"parent_id": "bad"}, 400),
            ({"parent_id": 9999999}, 404),
            ({"authorization_confirmed": "bad"}, 400),
            ({"description": 123}, 400),
            ({"description": "x" * 501}, 400),
            ({"name": 123}, 400),
            ({"name": ""}, 400),
        ):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/folders/{f_id}/",
                    data=json.dumps(bad_patch),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                expected_code,
            )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/folders/{f_id}/",
                data=json.dumps({"name": "Stale"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            409,
        )
        r_f_patch = self.client.patch(
            f"/api/v1/folders/{f_id}/",
            data=json.dumps(
                {
                    "name": "P5 Subfolder Renamed",
                    "description": None,
                    "parent_id": None,
                    "expected_updated_at": r_f_ok.json()["updated_at"],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_f_patch.status_code, 200)

        # Create material inside folder, delete folder, test parent_folder_deleted on material restore & folder restore
        mat_in_f = Material.objects.create(
            title="P5 In Folder Mat",
            folder_id=f_id,
            uploaded_by=self.manager,
            record_type=Material.RecordType.MATERIAL,
        )
        mat_in_f.groups.add(self.group)

        # Material PATCH validation branches
        inactive_cat = MaterialCategory.objects.create(name="Inactive P5 Cat", is_active=False)
        for bad_mat_patch, code in (
            ({"group_ids": []}, 400),
            ({"group_ids": [9999999]}, 404),
            ({"collection_ids": [9999999]}, 404),
            ({"category_id": "bad"}, 400),
            ({"category_id": inactive_cat.pk}, 400),
            ({"title": ""}, 400),
            ({"title": "x" * 256}, 400),
            ({"description": 123}, 400),
            ({"tags": 123}, 400),
        ):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/materials/{mat_in_f.pk}/",
                    data=json.dumps(bad_mat_patch),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                code,
            )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/materials/{mat_in_f.pk}/",
                data=json.dumps({"title": "Stale"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            409,
        )
        r_mat_patch = self.client.patch(
            f"/api/v1/materials/{mat_in_f.pk}/",
            data=json.dumps(
                {
                    "title": "P5 Updated Mat",
                    "description": None,
                    "category_id": None,
                    "expected_updated_at": mat_in_f.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_mat_patch.status_code, 200)

        # Material DELETE scope check (403), conflict (409) & Folder DELETE + Restore branches
        del_auth = {"HTTP_AUTHORIZATION": f"Bearer {mgr_del}"}
        self.assertEqual(
            self.client.delete(
                f"/api/v1/materials/{mat_in_f.pk}/",
                data=json.dumps({"expected_updated_at": "1999-01-01T00:00:00Z"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/materials/{mat_in_f.pk}/",
                data=json.dumps({"expected_updated_at": "1999-01-01T00:00:00Z"}),
                content_type="application/json",
                **del_auth,
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/folders/{f_id}/",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/folders/{f_id}/",
                **del_auth,
            ).status_code,
            200,
        )
        # Material restore fails while parent folder is still deleted -> 400 parent_folder_deleted
        r_m_rest_err = self.client.post(
            f"/api/v1/materials/{mat_in_f.pk}/restore/",
            data=json.dumps({}),
            content_type="application/json",
            **del_auth,
        )
        self.assertEqual(r_m_rest_err.status_code, 400)

        # Auditor SoD on folder restore -> 403; non-manager -> 403; bad parent_id -> 400; valid restore -> 200
        self.assertEqual(
            self.client.post(
                f"/api/v1/folders/{f_id}/restore/",
                data=json.dumps({}),
                content_type="application/json",
                **{"HTTP_AUTHORIZATION": f"Bearer {aud_tok}"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/folders/{f_id}/restore/",
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.contrib_rw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/folders/{f_id}/restore/",
                data=json.dumps({"name": 123}),
                content_type="application/json",
                **del_auth,
            ).status_code,
            400,
        )
        r_f_rest = self.client.post(
            f"/api/v1/folders/{f_id}/restore/",
            data=json.dumps({"name": "P5 Subfolder Restored", "parent_id": locked_parent.pk}),
            content_type="application/json",
            **del_auth,
        )
        self.assertEqual(r_f_rest.status_code, 200)
        # Restoring non-deleted folder -> 404
        self.assertEqual(
            self.client.post(
                f"/api/v1/folders/{f_id}/restore/",
                data=json.dumps({}),
                content_type="application/json",
                **del_auth,
            ).status_code,
            404,
        )

        # Delete & restore material directly
        self.assertEqual(
            self.client.delete(f"/api/v1/materials/{mat_in_f.pk}/", **del_auth).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{mat_in_f.pk}/restore/",
                data=json.dumps({}),
                content_type="application/json",
                **del_auth,
            ).status_code,
            200,
        )

    def test_api_project_memberships_and_settings_extra_branches(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        member_u = User.objects.create_user(username="p5_mem_extra", password="x")

        # 1) Add via POST, update via PATCH /memberships/<user_id>/, remove via DELETE /memberships/<user_id>/
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/memberships/",
                data=json.dumps({"username": member_u.username, "role": "bad_role"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/memberships/",
                data=json.dumps({"username": member_u.username, "role": "contributor"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/projects/{self.group.pk}/memberships/{member_u.pk}/",
                data=json.dumps({"role": "bad_role"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/projects/{self.group.pk}/memberships/9999999/",
                data=json.dumps({"role": "editor"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/projects/{self.group.pk}/memberships/{member_u.pk}/",
                data=json.dumps({"role": "editor"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/projects/{self.group.pk}/memberships/{member_u.pk}/",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )
        # Re-add and remove via query param on DELETE /memberships/
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/memberships/",
                data=json.dumps({"user_id": member_u.pk, "role": "viewer"}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/projects/{self.group.pk}/memberships/?user_id={member_u.pk}",
                **self._auth(self.mgr_rw),
            ).status_code,
            200,
        )

        # 2) /projects/<id>/settings/ validation & update branches
        for bad_settings in ({}, {"allow_public_write": "bad"}, {"allow_public_write": None}):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/projects/{self.group.pk}/settings/",
                    data=json.dumps(bad_settings),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                400,
            )
        r_set_ok = self.client.patch(
            f"/api/v1/projects/{self.group.pk}/settings/",
            data=json.dumps({"allow_public_write": False, "description": "Updated API desc"}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_set_ok.status_code, 200)

        # 3) /api/v1/folder-templates/ + apply-template dry_run & parent_folder_id + backfill-template dry_run
        from library.models import Folder, FolderTemplate

        tpl_res = self.client.post(
            "/api/v1/folder-templates/",
            data=json.dumps(
                {
                    "name": "P5 API Tpl",
                    "group_id": self.group.pk,
                    "structure_json": [{"name": "01_Spec", "description": "Spec docs", "children": ["Sub"]}],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(tpl_res.status_code, 201)
        tpl_id = tpl_res.json()["id"]
        # Duplicate template name -> 400; invalid node -> 400
        self.assertEqual(
            self.client.post(
                "/api/v1/folder-templates/",
                data=json.dumps({"name": "P5 API Tpl", "group_id": self.group.pk, "structure_json": ["A"]}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/folder-templates/",
                data=json.dumps({"name": "Bad Tpl", "group_id": self.group.pk, "structure_json": [123]}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            400,
        )
        root_f = Folder.objects.create(group=self.group, name="P5 Tpl Root", created_by=self.manager)
        r_apply_dry = self.client.post(
            f"/api/v1/projects/{self.group.pk}/apply-template/",
            data=json.dumps({"template_id": tpl_id, "parent_folder_id": root_f.pk, "dry_run": True}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_apply_dry.status_code, 200)
        self.assertTrue(r_apply_dry.json()["dry_run"])
        self.assertEqual(
            self.client.post(
                f"/api/v1/projects/{self.group.pk}/apply-template/",
                data=json.dumps({"template_id": tpl_id, "parent_folder_id": 9999999}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        r_apply_ok = self.client.post(
            f"/api/v1/projects/{self.group.pk}/apply-template/",
            data=json.dumps({"template_id": tpl_id, "parent_folder_id": root_f.pk}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_apply_ok.status_code, 200)
        r_bf_dry = self.client.post(
            f"/api/v1/projects/{self.group.pk}/backfill-template/",
            data=json.dumps({"template_id": tpl_id, "parent_folder_id": root_f.pk, "dry_run": True}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_bf_dry.status_code, 200)
        self.assertTrue(FolderTemplate.objects.filter(pk=tpl_id).exists())

        # 4) /api/v1/materials/<id>/cross-group-move/ & /api/v1/materials/<id>/adopt-metadata/ branches
        from django.core.files.uploadedfile import SimpleUploadedFile

        from library.models import ArchiveGroup, GroupMembership, Material, MaterialVersion

        target_grp = ArchiveGroup.objects.create(name="P5 Move Target Group")
        GroupMembership.objects.create(user=self.manager, group=target_grp, role="manager")
        target_fld = Folder.objects.create(group=target_grp, name="Move Dest", created_by=self.manager)

        move_mat = Material.objects.create(
            title="p5_auto_name.pdf",
            folder=root_f,
            uploaded_by=self.manager,
            record_type=Material.RecordType.THESIS,
        )
        move_mat.groups.add(self.group)
        MaterialVersion.objects.create(
            material=move_mat,
            version_number=1,
            original_file=SimpleUploadedFile("p5_auto_name.pdf", b"%PDF-1.4\n%p5"),
            original_name="p5_auto_name.pdf",
            extension="pdf",
            status=MaterialVersion.Status.READY,
            suggested_metadata={
                "title": "Adopted Thesis Title",
                "description": "Thesis abstract",
                "keywords": "thesis, kw",
                "document_date": "2024-06-01",
                "author": "Student Wang",
                "doi": "10.1000/thesis.1",
                "arxiv_id": "2406.00001",
                "year": "2024",
            },
            created_by=self.manager,
        )
        move_mat.current_version = move_mat.versions.first()
        move_mat.save(update_fields=["current_version"])

        # adopt-metadata on THESIS (hits title_is_auto, keywords, document_date, author, doi, arxiv_id, year)
        move_mat.refresh_from_db()
        r_adopt_th = self.client.post(
            f"/api/v1/materials/{move_mat.pk}/adopt-metadata/",
            data=json.dumps({"overwrite": True, "expected_updated_at": move_mat.updated_at.isoformat()}),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_adopt_th.status_code, 200)
        move_mat.refresh_from_db()
        self.assertEqual(move_mat.title, "Adopted Thesis Title")

        # adopt-metadata on PUBLICATION + PROJECT + MATERIAL
        for rtype, sugg in (
            (
                Material.RecordType.PUBLICATION,
                {
                    "title": "Adopted Pub API",
                    "author": "Author A",
                    "doi": "10.1000/pub.api.1",
                    "arxiv_id": "2501.00111",
                    "year": "2025",
                },
            ),
            (Material.RecordType.PROJECT, {"year": "2023", "author": "PI Chen"}),
        ):
            m_rt = Material.objects.create(
                title=f"RT {rtype}",
                folder=root_f,
                uploaded_by=self.manager,
                record_type=rtype,
            )
            m_rt.groups.add(self.group)
            v_rt = MaterialVersion.objects.create(
                material=m_rt,
                version_number=1,
                original_file=SimpleUploadedFile("rt.pdf", b"%PDF-1.4\n%rt"),
                original_name="rt.pdf",
                extension="pdf",
                status=MaterialVersion.Status.READY,
                suggested_metadata=sugg,
                created_by=self.manager,
            )
            m_rt.current_version = v_rt
            m_rt.save(update_fields=["current_version"])
            m_rt.refresh_from_db()
            self.assertEqual(
                self.client.post(
                    f"/api/v1/materials/{m_rt.pk}/adopt-metadata/",
                    data=json.dumps({"overwrite": True, "expected_updated_at": m_rt.updated_at.isoformat()}),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                200,
            )

        # cross-group-move errors & success
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/9999999/cross-group-move/",
                data=json.dumps({"target_group_id": target_grp.pk}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        for bad_mv, code in (
            ({"target_group_id": "bad"}, 400),
            ({"target_group_id": 9999999}, 404),
            ({"target_group_id": target_grp.pk, "target_folder_id": 9999999}, 404),
            ({"target_group_id": target_grp.pk, "expected_updated_at": "1999-01-01T00:00:00Z"}, 409),
        ):
            self.assertEqual(
                self.client.post(
                    f"/api/v1/materials/{move_mat.pk}/cross-group-move/",
                    data=json.dumps(bad_mv),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                code,
            )
        move_mat.refresh_from_db()
        r_mv_ok = self.client.post(
            f"/api/v1/materials/{move_mat.pk}/cross-group-move/",
            data=json.dumps(
                {
                    "target_group_id": target_grp.pk,
                    "target_folder_id": target_fld.pk,
                    "expected_updated_at": move_mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_mv_ok.status_code, 200)

        # 5) /api/v1/materials/suggested-metadata/review/ full 15-field adopt across PUBLICATION, THESIS, PROJECT, MATERIAL
        from library.models import Journal

        j_rev = Journal.objects.create(name="P5 Review Link Journal", issn="3333-4444")
        rev_cases = [
            (
                Material.RecordType.PUBLICATION,
                "p5_rev_pub.pdf",
                {
                    "title": "P5 Rev Full Pub",
                    "description": "Rev abstract",
                    "keywords": "kw1, kw2",
                    "author": "Rev Author",
                    "doi": "10.1000/rev.pub.1",
                    "arxiv_id": "2502.00001",
                    "publication_date": "2025-02-14",
                    "journal_name": "P5 Review Link Journal",
                    "issn": "3333-4444",
                    "volume": "10",
                    "issue": "2",
                    "pages": "1-12",
                    "url": "https://example.org/rev",
                },
            ),
            (
                Material.RecordType.THESIS,
                "p5_rev_thesis.pdf",
                {"author": "Thesis Rev", "document_date": "2024-05-01", "year": "2024"},
            ),
            (Material.RecordType.PROJECT, "p5_rev_proj.pdf", {"year": "2023"}),
            (
                Material.RecordType.MATERIAL,
                "p5_rev_mat.pdf",
                {"author": "Gen Author", "doi": "10.1000/rev.gen", "arxiv_id": "2401.11111", "year": "2024"},
            ),
        ]
        rev_items = []
        for rtype, fname, sugg in rev_cases:
            rm = Material.objects.create(
                title=fname,
                folder=root_f,
                uploaded_by=self.manager,
                record_type=rtype,
            )
            rm.groups.add(self.group)
            rv = MaterialVersion.objects.create(
                material=rm,
                version_number=1,
                original_file=SimpleUploadedFile(fname, b"%PDF-1.4\n%rev"),
                original_name=fname,
                extension="pdf",
                status=MaterialVersion.Status.READY,
                suggested_metadata=sugg,
                created_by=self.manager,
            )
            rm.current_version = rv
            rm.save(update_fields=["current_version"])
            rm.refresh_from_db()
            rev_items.append({"material_id": rm.pk, "expected_updated_at": rm.updated_at.isoformat()})

        r_rev_all = self.client.post(
            "/api/v1/materials/suggested-metadata/review/",
            data=json.dumps(
                {
                    "action": "accept",
                    "material_ids": [x["material_id"] for x in rev_items],
                    "expected_updated_ats": {str(x["material_id"]): x["expected_updated_at"] for x in rev_items},
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_rev_all.status_code, 200)
        self.assertEqual(r_rev_all.json()["succeeded"], 4)
        pub_rev_mat = Material.objects.get(pk=rev_items[0]["material_id"])
        self.assertEqual(pub_rev_mat.publication.journal_id, j_rev.pk)
        self.assertEqual(pub_rev_mat.publication.publication_year, 2025)
        self.assertEqual(pub_rev_mat.publication.publication_month, 2)

        # items-format, single material_id mode (404 / 409 / noop / dismiss) on suggested-metadata/review/
        for bad_items in ({"action": "accept", "items": "not-list"}, {"action": "accept", "items": [123]}):
            self.assertEqual(
                self.client.post(
                    "/api/v1/materials/suggested-metadata/review/",
                    data=json.dumps(bad_items),
                    content_type="application/json",
                    **self._auth(self.mgr_rw),
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_id": 9999999}),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps(
                    {
                        "action": "accept",
                        "material_id": pub_rev_mat.pk,
                        "expected_updated_at": "1999-01-01T00:00:00Z",
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_rw),
            ).status_code,
            409,
        )
        pub_rev_mat.refresh_from_db()
        r_single_noop = self.client.post(
            "/api/v1/materials/suggested-metadata/review/",
            data=json.dumps(
                {
                    "action": "accept",
                    "material_id": pub_rev_mat.pk,
                    "expected_updated_at": pub_rev_mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_rw),
        )
        self.assertEqual(r_single_noop.status_code, 200)
        self.assertEqual(r_single_noop.json()["status"], "noop")

        # 6) Management UI parity branches (manage_tags, manage_folder_templates, manage_bulk_metadata, manage_groups)
        from django.urls import reverse

        from library.models import Tag

        staff_mgr = User.objects.create_user(username="p5_staff_mgr", password="x", is_staff=True)
        self.client.force_login(staff_mgr)
        t_src = Tag.objects.create(name="P5SrcTag")
        pub_rev_mat.tags = "P5SrcTag"
        pub_rev_mat.save(update_fields=["tags"])
        self.assertEqual(self.client.get(reverse("manage_tags"), {"q": "P5"}).status_code, 200)
        self.assertEqual(
            self.client.post(
                reverse("manage_tags"),
                {"source_tag_id": "9999999", "target_name": "P5RenamedTag"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("manage_tags"),
                {"source_tag_id": str(t_src.pk), "target_name": "P5RenamedTag"},
            ).status_code,
            302,
        )

        # manage_folder_templates GET / create / edit / delete
        self.assertEqual(self.client.get(reverse("manage_folder_templates"), {"q": "P5"}).status_code, 200)
        r_tpl_new = self.client.post(
            reverse("manage_folder_templates"),
            {
                "name": "P5 Web Tpl",
                "description": "Web tpl",
                "group": str(self.group.pk),
                "paths_text": "*Req1\nOpt [required]",
                "is_active": "on",
            },
        )
        self.assertEqual(r_tpl_new.status_code, 302)
        web_tpl = FolderTemplate.objects.get(name="P5 Web Tpl")
        self.assertEqual(self.client.get(reverse("edit_folder_template", args=[web_tpl.pk])).status_code, 200)
        self.assertEqual(
            self.client.post(
                reverse("manage_folder_templates"),
                {"action": "delete", "template_id": str(web_tpl.pk)},
            ).status_code,
            302,
        )

        # manage_bulk_metadata template download + invalid JSON confirm + invalid file
        self.assertEqual(
            self.client.get(reverse("manage_bulk_metadata"), {"download_template": "csv"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("manage_bulk_metadata"), {"download_template": "xlsx"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("manage_bulk_metadata"),
                {"action": "confirm", "payload_json": "bad-json"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("manage_bulk_metadata"),
                {"action": "preview"},
            ).status_code,
            400,
        )

        # manage_groups secret + auditor SoD validation + manage_audit_export
        from library.models import UserAccountState

        aud_grp_u = User.objects.create_user(username="p5_grp_aud_sod", password="x")
        UserAccountState.objects.create(user=aud_grp_u, security_role="auditor", must_change_password=False)
        self.assertEqual(
            self.client.post(
                reverse("manage_groups"),
                {
                    "name": "P5 Secret SoD Group",
                    "sensitivity": "secret",
                    "members": [str(aud_grp_u.pk)],
                },
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("manage_audit_export"), {"format": "csv"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("manage_audit_export"), {"format": "jsonl"}).status_code,
            200,
        )

        # manage_bulk_metadata CSV dry-run + confirm + atomic rollback + conflict 409
        bm_csv = f"material_id,title,tags\n{pub_rev_mat.pk},P5 Bulk Meta Updated,bulktag\n".encode()
        r_bm_prev = self.client.post(
            reverse("manage_bulk_metadata"),
            {"action": "preview", "metadata_file": SimpleUploadedFile("bm.csv", bm_csv, content_type="text/csv")},
        )
        self.assertEqual(r_bm_prev.status_code, 200)
        pub_rev_mat.refresh_from_db()
        r_bm_conf = self.client.post(
            reverse("manage_bulk_metadata"),
            {
                "action": "confirm",
                "payload_json": json.dumps(
                    [
                        {
                            "material_id": str(pub_rev_mat.pk),
                            "title": "P5 Bulk Meta Updated",
                            "tags": "bulktag",
                            "expected_updated_at": pub_rev_mat.updated_at.isoformat(),
                        }
                    ]
                ),
            },
        )
        self.assertEqual(r_bm_conf.status_code, 200)
        # Conflict 409 on stale expected_updated_at
        self.assertEqual(
            self.client.post(
                reverse("manage_bulk_metadata"),
                {
                    "action": "confirm",
                    "payload_json": json.dumps(
                        [
                            {
                                "material_id": str(pub_rev_mat.pk),
                                "title": "Stale",
                                "expected_updated_at": "1999-01-01T00:00:00Z",
                            }
                        ]
                    ),
                },
            ).status_code,
            409,
        )
        # Atomic rollback on invalid material_id -> 400
        self.assertEqual(
            self.client.post(
                reverse("manage_bulk_metadata"),
                {
                    "action": "confirm",
                    "atomic": "1",
                    "payload_json": json.dumps([{"material_id": "9999999", "title": "Missing"}]),
                },
            ).status_code,
            400,
        )


class CliAndMcpExtensionTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.cli = _load_script_module("ext_cli", CLI_PATH)
        self.mcp = _load_script_module("ext_mcp", MCP_PATH)
        self.parser = self.cli.build_parser()

    def test_cli_stdlib_contract_and_new_subcommands(self):
        tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("django", imported)
        self.assertNotIn("requests", imported)
        self.assertNotIn("teaminfo_mcp", imported)

        calls: list[dict] = []
        stream_calls: list[dict] = []

        def _fake_api(**kwargs):
            calls.append(kwargs)
            return {"ok": True, "items": []}

        def _fake_stream(_args, **kwargs):
            stream_calls.append(kwargs)
            return 0

        fake_creds = {"base_url": "http://127.0.0.1:8000", "token": "ti_pat_00000000_x"}
        with (
            mock.patch.object(self.cli, "_resolve_credentials", return_value=fake_creds),
            mock.patch.object(self.cli, "_api_request_json", side_effect=_fake_api),
            mock.patch.object(self.cli, "_download_stream", side_effect=_fake_stream),
            mock.patch.object(self.cli, "_emit_output", return_value=None),
        ):
            self.assertEqual(
                self.cli.main(
                    [
                        "journals",
                        "list",
                        "--cas-partition",
                        "unclassified",
                        "--ccf-rank",
                        "unclassified",
                        "--filter",
                        "unclassified",
                    ]
                ),
                0,
            )
            self.assertEqual(self.cli.main(["journals", "sync", "--apply", "--overwrite", "--merge-conferences"]), 0)
            self.assertEqual(self.cli.main(["journals", "merge", "10", "--source-ids", "11,12"]), 0)
            self.assertEqual(
                self.cli.main(
                    [
                        "publications",
                        "--format",
                        "json",
                        "--cas-partition",
                        "unclassified",
                        "--ccf-rank",
                        "unclassified",
                        "--author-role",
                        "unspecified",
                    ]
                ),
                0,
            )
            self.assertEqual(
                self.cli.main(
                    [
                        "publications-compile",
                        "--bundle-title",
                        "Grant2026",
                        "--no-pdfs",
                        "--include-notes",
                        "--no-stats-sheet",
                    ]
                ),
                0,
            )
            self.assertEqual(self.cli.main(["suggested-metadata", "list", "--group", "3", "--q", "llm"]), 0)
            self.assertEqual(
                self.cli.main(
                    ["suggested-metadata", "accept", "55", "--fields", "title,doi", "--expected-updated-at", "99"]
                ),
                0,
            )
            self.assertEqual(self.cli.main(["suggested-metadata", "dismiss", "56"]), 0)
            self.assertEqual(self.cli.main(["reextract", "77", "--expected-updated-at", "123"]), 0)
            self.assertEqual(
                self.cli.main(
                    [
                        "bulk-review",
                        "--ids",
                        "1,2",
                        "--expected-updated-at",
                        "555",
                        "--lifecycle-status",
                        "in_review",
                        "--assigned-reviewer",
                        "alice",
                        "--due-date",
                        "2027-02-01",
                    ]
                ),
                0,
            )
            self.assertEqual(
                self.cli.main(["bulk-metadata", "--rows-json", '[{"material_id":1,"title":"T"}]', "--atomic"]),
                0,
            )
            self.assertEqual(self.cli.main(["template-backfill", "9", "--template-id", "4", "--dry-run"]), 0)
            self.assertEqual(self.cli.main(["apply-template", "9", "4", "--dry-run"]), 0)

        self.assertEqual(calls[0]["path"], "/api/v1/journals/")
        self.assertEqual(
            dict(calls[0]["query_items"]),
            {"filter": "unclassified", "cas_partition": "unclassified", "ccf_rank": "unclassified"},
        )
        self.assertEqual(calls[1]["path"], "/api/v1/journals/sync/")
        self.assertEqual(
            calls[1]["json_body"],
            {"dry_run": False, "overwrite": True, "merge_conferences": True, "create_missing": True},
        )
        self.assertEqual(calls[2]["path"], "/api/v1/journals/merge/")
        self.assertEqual(calls[2]["json_body"], {"target_id": 10, "source_ids": [11, 12]})
        self.assertEqual(calls[3]["path"], "/api/v1/publications/")
        self.assertEqual(
            dict(calls[3]["query_items"]),
            {
                "format": "json",
                "cas_partition": "unclassified",
                "ccf_rank": "unclassified",
                "author_role": "unspecified",
            },
        )
        self.assertEqual(stream_calls[0]["path"], "/api/v1/publications/compile/")
        self.assertEqual(
            dict(stream_calls[0]["query_items"]),
            {
                "bundle_title": "Grant2026",
                "include_pdfs": "false",
                "include_notes": "true",
                "include_stats_sheet": "false",
            },
        )
        self.assertEqual(calls[4]["path"], "/api/v1/materials/suggested-metadata/")
        self.assertEqual(calls[5]["path"], "/api/v1/materials/suggested-metadata/review/")
        self.assertEqual(
            calls[5]["json_body"],
            {"action": "accept", "material_id": 55, "expected_updated_at": "99", "fields": ["title", "doi"]},
        )
        self.assertEqual(calls[6]["json_body"], {"action": "dismiss", "material_id": 56})
        self.assertEqual(calls[7]["path"], "/api/v1/materials/77/reextract/")
        self.assertEqual(calls[8]["path"], "/api/v1/materials/batch-organize/")
        self.assertEqual(calls[8]["json_body"]["operations"]["assigned_reviewer"], "alice")
        self.assertEqual(calls[9]["path"], "/api/v1/materials/bulk-metadata/")
        self.assertTrue(calls[9]["json_body"]["atomic"])
        self.assertEqual(calls[10]["path"], "/api/v1/projects/9/backfill-template/")
        self.assertTrue(calls[10]["json_body"]["dry_run"])
        self.assertEqual(calls[11]["path"], "/api/v1/projects/9/apply-template/")
        self.assertTrue(calls[11]["json_body"]["dry_run"])

    def test_mcp_extension_tools_schemas_profiles_and_builders(self):
        new_tools = (
            "teaminfo_journals_list",
            "teaminfo_journals_sync",
            "teaminfo_journals_merge",
            "teaminfo_suggested_metadata_list",
            "teaminfo_suggested_metadata_review",
            "teaminfo_material_reextract",
            "teaminfo_bulk_review",
            "teaminfo_folder_template_backfill",
        )
        for name in new_tools:
            self.assertIn(name, self.mcp.TOOL_SPECS)
            schema = self.mcp.TOOL_SPECS[name]["inputSchema"]
            self.assertIs(schema.get("additionalProperties"), False)
            for forbidden in ("token", "cookie", "hard_purge"):
                self.assertNotIn(forbidden, schema.get("properties", {}))

        union = self.mcp.TOOL_PROFILES["research"] | self.mcp.TOOL_PROFILES["collab"] | self.mcp.TOOL_PROFILES["admin"]
        self.assertEqual(union, set(self.mcp.TOOL_SPECS.keys()))

        self.assertEqual(
            self.mcp._build_journals_list_args({"cas_partition": "unclassified", "ccf_rank": "unclassified"})[0],
            ["journals", "list", "--cas-partition=unclassified", "--ccf-rank=unclassified"],
        )
        self.assertEqual(
            self.mcp._build_journals_sync_args({"dry_run": False, "overwrite": True, "merge_conferences": True})[0],
            ["journals", "sync", "--apply", "--overwrite", "--merge-conferences"],
        )
        self.assertEqual(
            self.mcp._build_journals_merge_args({"target_id": 5, "source_ids": [6, 7]})[0],
            ["journals", "merge", "--source-ids=6,7", "--", "5"],
        )
        self.assertEqual(
            self.mcp._build_suggested_metadata_review_args(
                {"action": "accept", "material_id": 12, "fields": ["title", "doi"]}
            )[0],
            ["suggested-metadata", "accept", "--material-ids=12", "--fields=title", "--fields=doi"],
        )
        self.assertEqual(
            self.mcp._build_material_reextract_args({"material_id": 12, "expected_updated_at": "456"})[0],
            ["reextract", "--expected-updated-at=456", "--", "12"],
        )
        self.assertEqual(
            self.mcp._build_bulk_review_args(
                {"ids": [1, 2], "lifecycle_status": "in_review", "assigned_reviewer": "alice", "dry_run": False}
            )[0],
            ["bulk-review", "--ids=1,2", "--lifecycle-status=in_review", "--assigned-reviewer=alice"],
        )
        self.assertEqual(
            self.mcp._build_folder_template_backfill_args({"group_id": 9, "template_id": 4, "dry_run": True})[0],
            ["folder-template", "backfill", "--template-id=4", "--dry-run", "--", "9"],
        )
        self.assertEqual(
            self.mcp._build_publications_compile_args(
                {
                    "bundle_title": "B",
                    "include_pdfs": False,
                    "include_notes": True,
                    "include_stats_sheet": False,
                    "cas_partition": "unclassified",
                }
            )[0],
            [
                "publications-compile",
                "--bundle-title=B",
                "--cas-partition=unclassified",
                "--no-pdfs",
                "--include-notes",
                "--no-stats-sheet",
            ],
        )

        # Mocked tools/call dispatch through MCP
        cli_mod = self.mcp._get_cli_module()
        with mock.patch.object(cli_mod, "main", return_value=0) as mock_main:
            res = self.mcp._call_tool("teaminfo_material_reextract", {"material_id": 12})
        self.assertFalse(res["isError"])
        self.assertIn("reextract", mock_main.call_args[0][0])

    def test_mcp_no_duplicate_cas_ccf_args_in_search_and_export(self):
        search_cli, _ = self.mcp._build_search_args({"cas_partition": "1区", "ccf_rank": "A", "q": "uav"})
        self.assertEqual(search_cli.count("--cas-partition=1区"), 1)
        self.assertEqual(search_cli.count("--ccf-rank=A"), 1)

        export_cli, _ = self.mcp._build_materials_export_args(
            {"cas_partition": "2区", "ccf_rank": "B", "format": "csv"}
        )
        self.assertEqual(export_cli.count("--cas-partition=2区"), 1)
        self.assertEqual(export_cli.count("--ccf-rank=B"), 1)

    def test_mcp_core_profile_budget_backward_compat_and_forbidden_fields(self):
        self.assertEqual(
            set(self.mcp.TOOL_PROFILES.keys()),
            {"core", "read", "research", "collab", "admin", "all"},
        )
        core_tools = self.mcp._resolve_active_tool_names(profile="core")
        self.assertGreaterEqual(len(core_tools), 16)
        self.assertLessEqual(len(core_tools), 22)

        list_resp = self.mcp.handle_jsonrpc_line(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            allowed_tools=core_tools,
        )
        serialized_bytes = len(json.dumps(list_resp["result"]["tools"], ensure_ascii=False).encode("utf-8"))
        full_resp_bytes = len(json.dumps(list_resp, ensure_ascii=False).encode("utf-8"))
        self.assertLess(serialized_bytes, 15360)
        self.assertLess(full_resp_bytes, 15360)

        # Subprocess --profile core smoke check
        reqs = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
        proc_core = subprocess.run(
            [sys.executable, str(MCP_PATH), "--profile", "core"],
            input=reqs,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        core_payload = json.loads(proc_core.stdout.splitlines()[0])["result"]["tools"]
        self.assertEqual({t["name"] for t in core_payload}, core_tools)
        self.assertIn("teaminfo_stats_research", core_tools)
        self.assertIn("teaminfo_synthesize_evidence", core_tools)
        self.assertIn("teaminfo_governance_audit", core_tools)

        # Backward compatibility of existing 5 profiles
        read_tools = self.mcp._resolve_active_tool_names(profile="read")
        for name in read_tools:
            self.assertTrue(self.mcp.TOOL_SPECS[name]["annotations"]["readOnlyHint"], name)
        self.assertTrue({"teaminfo_search", "teaminfo_cite", "teaminfo_stats_research"}.issubset(read_tools))
        self.assertNotIn("teaminfo_upload", read_tools)
        self.assertEqual(
            self.mcp.TOOL_PROFILES["research"] | self.mcp.TOOL_PROFILES["collab"] | self.mcp.TOOL_PROFILES["admin"],
            set(self.mcp.TOOL_SPECS.keys()),
        )
        self.assertEqual(self.mcp.TOOL_PROFILES["all"], set(self.mcp.TOOL_SPECS.keys()))

        # Strict recursive forbidden-field check across all tool schemas
        def _collect_schema_keys(node):
            keys = set()
            if isinstance(node, dict):
                props = node.get("properties")
                if isinstance(props, dict):
                    for k, v in props.items():
                        keys.add(k)
                        keys.update(_collect_schema_keys(v))
                for k, v in node.items():
                    if k != "properties":
                        keys.update(_collect_schema_keys(v))
            elif isinstance(node, list):
                for item in node:
                    keys.update(_collect_schema_keys(item))
            return keys

        for tool_name, spec in self.mcp.TOOL_SPECS.items():
            schema = spec["inputSchema"]
            self.assertIs(schema.get("additionalProperties"), False, tool_name)
            all_keys = _collect_schema_keys(schema)
            for forbidden in ("token", "cookie", "hard_purge"):
                self.assertNotIn(forbidden, all_keys, f"{tool_name} must not expose {forbidden}")

    def test_cli_stats_research_and_mcp_stats_research(self):
        fake_creds = {"base_url": "http://127.0.0.1:8000", "token": "ti_pat_00000000_x"}
        sample_stats = {
            "ok": True,
            "filters": {"group_id": 2, "year_from": 2023, "year_to": 2026},
            "overview": {
                "accessible_group_count": 1,
                "target_group_count": 1,
                "total_publications": 5,
                "publications_with_file": 4,
                "publications_without_file": 1,
                "unclassified_cas_count": 1,
                "unclassified_ccf_count": 1,
                "unspecified_author_role_count": 0,
                "template_completion_rate": 80.0,
                "review_overdue": 1,
                "review_sla_on_time_rate": 75.0,
            },
            "cas_distribution": [{"key": "1区", "label": "中科院 1区", "count": 4, "percent": 80.0}],
            "ccf_distribution": [{"key": "A", "label": "CCF-A", "count": 4, "percent": 80.0}],
            "year_series": [{"year": 2025, "label": "2025", "count": 5}],
            "review_sla": {"overdue_count": 1, "unassigned_in_review_count": 0},
            "template_completeness": {"total_required": 5, "completed_required": 4},
        }
        calls: list[dict] = []

        def _fake_api(**kwargs):
            calls.append(kwargs)
            return sample_stats

        with (
            mock.patch.object(self.cli, "_resolve_credentials", return_value=fake_creds),
            mock.patch.object(self.cli, "_api_request_json", side_effect=_fake_api),
        ):
            buf_json = io.StringIO()
            with mock.patch("sys.stdout", buf_json):
                rc = self.cli.main(
                    ["stats-research", "--group", "2", "--year-from", "2023", "--year-to", "2026", "--json"]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf_json.getvalue())["overview"]["total_publications"], 5)

            buf_tbl = io.StringIO()
            with mock.patch("sys.stdout", buf_tbl):
                rc_tbl = self.cli.main(["stats-research", "--table"])
            self.assertEqual(rc_tbl, 0)
            self.assertIn("total_publications", buf_tbl.getvalue())

            buf_human = io.StringIO()
            with mock.patch("sys.stdout", buf_human):
                rc_human = self.cli.main(["stats-research"])
            self.assertEqual(rc_human, 0)
            self.assertIn("review_sla_on_time_rate", buf_human.getvalue())

            # Validation failures -> exit 2
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(self.cli.main(["stats-research", "--group", "0"]), 2)
                self.assertEqual(self.cli.main(["stats-research", "--year-from", "1800"]), 2)
                self.assertEqual(self.cli.main(["stats-research", "--year-to", "2200"]), 2)
                self.assertEqual(self.cli.main(["stats-research", "--year-from", "2026", "--year-to", "2024"]), 2)

        self.assertEqual(calls[0]["path"], "/api/v1/stats/research/")
        self.assertEqual(dict(calls[0]["query_items"]), {"group": "2", "year_from": "2023", "year_to": "2026"})

        # MCP teaminfo_stats_research
        self.assertTrue(self.mcp.TOOL_SPECS["teaminfo_stats_research"]["annotations"]["readOnlyHint"])
        self.assertEqual(
            self.mcp._build_stats_research_args({"group": 2, "year_from": 2023, "year_to": 2026})[0],
            ["stats-research", "--group=2", "--year-from=2023", "--year-to=2026"],
        )
        bad_resp = self.mcp.handle_jsonrpc_line(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "teaminfo_stats_research",
                        "arguments": {"year_from": 2026, "year_to": 2024},
                    },
                }
            )
        )
        self.assertEqual(bad_resp["error"]["code"], -32602)

    def test_mcp_composite_synthesize_evidence_and_governance_audit(self):
        self.assertTrue(self.mcp.TOOL_SPECS["teaminfo_synthesize_evidence"]["annotations"]["readOnlyHint"])
        self.assertTrue(self.mcp.TOOL_SPECS["teaminfo_governance_audit"]["annotations"]["readOnlyHint"])

        # Blank query rejected with -32602
        blank_resp = self.mcp.handle_jsonrpc_line(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_synthesize_evidence", "arguments": {"query": "   "}},
                }
            )
        )
        self.assertEqual(blank_resp["error"]["code"], -32602)

        # Mocked _exec_cli for synthesize_evidence (material 11 has page_number in passage; material 12 uses page-matches fallback)
        def _fake_exec_synth(cli_args, stdin_text=None, *, force_subprocess=False):
            cmd = cli_args[0]
            if cmd == "search-passages":
                return (
                    0,
                    json.dumps(
                        {
                            "query": "UAV path planning",
                            "total_items": 3,
                            "items": [
                                {
                                    "material_id": 11,
                                    "title": "UAV Path Planning Survey",
                                    "page_number": 4,
                                    "score": 0.95,
                                    "snippet": "A* improves UAV path planning.",
                                    "char_start": 10,
                                    "char_end": 50,
                                },
                                {
                                    "material_id": 11,
                                    "title": "UAV Path Planning Survey",
                                    "page_number": 7,
                                    "score": 0.88,
                                    "snippet": "Multi-objective formulation.",
                                    "char_start": 100,
                                    "char_end": 140,
                                },
                                {
                                    "material_id": 12,
                                    "title": "Field Notes ti_pat_secret_123",
                                    "page_number": None,
                                    "score": 0.72,
                                    "snippet": "Trajectory smoothing.",
                                    "char_start": 0,
                                    "char_end": 30,
                                },
                            ],
                        }
                    ),
                    "",
                )
            if cmd == "get":
                mid = int(cli_args[-1])
                return (
                    0,
                    json.dumps(
                        {
                            "id": mid,
                            "title": f"Paper {mid}",
                            "record_type": "publication",
                            "publication": {
                                "authors": "Alice, Bob",
                                "publication_year": 2025,
                                "journal_name": "IEEE TEVC",
                                "doi": f"10.1109/test.{mid}",
                            },
                            "citations": {
                                "bibtex": f"@article{{p{mid}, title={{Paper {mid}}}}}",
                                "gbt7714": f"[1] Alice. Paper {mid}[J]. 2025.",
                            },
                        }
                    ),
                    "",
                )
            if cmd == "page-matches":
                return (
                    0,
                    json.dumps({"material_id": 12, "matches": [{"page_number": 3, "score": 0.8, "snippet": "p3"}]}),
                    "",
                )
            return 2, "", "unexpected"

        with mock.patch.object(self.mcp, "_exec_cli", side_effect=_fake_exec_synth):
            res = self.mcp._call_tool(
                "teaminfo_synthesize_evidence",
                {"query": "UAV path planning", "citation_format": "gbt7714", "max_materials": 5},
            )
        self.assertFalse(res["isError"])
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(payload["material_count"], 2)
        self.assertEqual(payload["total_passage_hits"], 3)
        self.assertEqual(payload["evidence"][0]["matched_pages"], [4, 7])
        self.assertEqual(payload["evidence"][1]["matched_pages"], [3])
        self.assertIn("[1] Alice. Paper 11[J]. 2025.", payload["combined_citations"])
        self.assertNotIn("ti_pat_secret_123", res["content"][0]["text"])

        # Mocked _exec_cli for governance_audit
        def _fake_exec_audit(cli_args, stdin_text=None, *, force_subprocess=False):
            cmd = cli_args[0]
            if cmd == "stats-research":
                return (
                    0,
                    json.dumps(
                        {
                            "filters": {"group_id": 3, "year_from": None, "year_to": None},
                            "overview": {"unclassified_cas_count": 2, "unclassified_ccf_count": 1},
                            "review_sla": {"overdue_count": 1, "unassigned_in_review_count": 2},
                            "template_completeness": {"total_required": 4, "completed_required": 3},
                        }
                    ),
                    "",
                )
            if cmd == "suggested-metadata":
                return (
                    0,
                    json.dumps(
                        {
                            "items": [
                                {
                                    "material_id": 91,
                                    "title": "scan.pdf",
                                    "record_type": "publication",
                                    "is_locked": False,
                                    "blank_fields": [{"key": "title"}, {"key": "doi"}],
                                }
                            ],
                            "pagination": {"total_items": 7},
                        }
                    ),
                    "",
                )
            if cmd == "journals":
                return (
                    0,
                    json.dumps(
                        {
                            "items": [
                                {
                                    "id": 5,
                                    "name": "Unclassified Conf",
                                    "abbreviation": "UC",
                                    "cas_partition": "",
                                    "ccf_rank": "",
                                    "publication_count": 2,
                                }
                            ],
                            "pagination": {"total_items": 3},
                        }
                    ),
                    "",
                )
            return 2, "", "unexpected"

        with mock.patch.object(self.mcp, "_exec_cli", side_effect=_fake_exec_audit):
            audit_res = self.mcp._call_tool("teaminfo_governance_audit", {"group": 3, "sample_limit": 5})
        self.assertFalse(audit_res["isError"])
        audit_payload = json.loads(audit_res["content"][0]["text"])
        self.assertEqual(audit_payload["suggested_metadata_queue"]["pending_count"], 7)
        self.assertEqual(audit_payload["unclassified_journals"]["unclassified_count"], 3)
        self.assertGreaterEqual(len(audit_payload["action_items"]), 4)

        # SKILL.md strict word count < 500
        skill_md_path = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "SKILL.md"
        self.assertLess(len(skill_md_path.read_text(encoding="utf-8").split()), 500)
