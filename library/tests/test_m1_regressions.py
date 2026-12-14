from datetime import date, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.template import Context, Template
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    PublicationMetadata,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from ..search import search_document, search_materials
from ..services.folders import create_folder, get_or_create_folder
from ..services.uploads import create_version, rollback_blob_cleanup
from ..services.validation import MAX_DB_INT32, MAX_DB_INT64, parse_ascii_int, parse_safe_date


class M1SecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.superuser = users.objects.create_superuser("m1-superuser", password="Safe-password-!2026")
        cls.staff = users.objects.create_user("m1-staff", password="Safe-password-!2026", is_staff=True)
        cls.member = users.objects.create_user("m1-member", password="Safe-password-!2026")
        cls.active_group = ArchiveGroup.objects.create(name="活跃项目")
        cls.active_group.members.add(cls.member)
        cls.inactive_group = ArchiveGroup.objects.create(name="停用项目", is_active=False)
        cls.public_group = ArchiveGroup.objects.create(name="公共资料", is_public=True)
        cls.member.archive_groups.add(cls.inactive_group, cls.public_group)
        UserAccountState.objects.create(user=cls.superuser, must_change_password=False)
        UserAccountState.objects.create(user=cls.staff, must_change_password=False)
        UserAccountState.objects.create(user=cls.member, must_change_password=False)

    def test_be02_staff_cannot_view_edit_or_escalate_superuser_or_self_deactivate(self):
        self.client.force_login(self.staff)
        list_resp = self.client.get(reverse("manage_users"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertNotIn(self.superuser, list(list_resp.context["users"]))
        self.assertEqual(self.client.get(reverse("edit_managed_user", args=[self.superuser.pk])).status_code, 404)
        self.assertEqual(
            self.client.post(
                reverse("edit_managed_user", args=[self.superuser.pk]),
                {"username": self.superuser.username, "is_active": ""},
            ).status_code,
            404,
        )
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)

        # Non-superuser staff cannot grant is_staff to a regular member and preserves historical groups
        resp = self.client.post(
            reverse("edit_managed_user", args=[self.member.pk]),
            {
                "username": self.member.username,
                "first_name": "张",
                "last_name": "三",
                "email": "",
                "is_active": "on",
                "is_staff": "on",
                "archive_groups": [self.active_group.pk],
            },
        )
        self.assertRedirects(resp, reverse("manage_users"))
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_staff)
        self.assertSetEqual(
            set(self.member.archive_groups.all()),
            {self.active_group, self.inactive_group, self.public_group},
        )

        # Staff cannot self-deactivate
        self_resp = self.client.post(
            reverse("edit_managed_user", args=[self.staff.pk]),
            {
                "username": self.staff.username,
                "first_name": "",
                "last_name": "",
                "email": "",
                "archive_groups": [],
            },
        )
        self.assertEqual(self_resp.status_code, 200)
        self.assertIn("is_active", self_resp.context["form"].errors)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.is_active)

    def test_sec01_trusted_proxy_ip_extraction_and_login_throttling(self):
        # Untrusted peer cannot spoof X-Forwarded-For
        with override_settings(TRUSTED_PROXY_CIDRS=["10.0.0.0/8"]):
            self.client.post(
                reverse("login"),
                {"username": self.member.username, "password": "wrong"},
                REMOTE_ADDR="198.51.100.77",
                HTTP_X_FORWARDED_FOR="203.0.113.1",
                HTTP_X_REAL_IP="203.0.113.2",
            )
            last_log = AuditLog.objects.filter(action="login.failure").first()
            self.assertEqual(last_log.details["remote_ip"], "198.51.100.77")

            # Trusted proxy uses rightmost untrusted X-Forwarded-For IP
            for _ in range(4):
                self.client.post(
                    reverse("login"),
                    {"username": self.member.username, "password": "wrong"},
                    REMOTE_ADDR="10.0.0.5",
                    HTTP_X_FORWARDED_FOR="203.0.113.9, 198.51.100.12, 10.0.0.2",
                )
            last_log = AuditLog.objects.filter(action="login.failure").first()
            self.assertEqual(last_log.details["remote_ip"], "198.51.100.12")

            # 5th failure from same IP hits threshold; 6th returns 429 without calling authenticate
            self.client.post(
                reverse("login"),
                {"username": self.member.username, "password": "wrong"},
                REMOTE_ADDR="10.0.0.5",
                HTTP_X_FORWARDED_FOR="198.51.100.12",
            )
            with patch("library.views.authenticate") as auth_mock:
                throttled = self.client.post(
                    reverse("login"),
                    {"username": self.member.username, "password": "Safe-password-!2026"},
                    REMOTE_ADDR="10.0.0.5",
                    HTTP_X_FORWARDED_FOR="198.51.100.12",
                )
            self.assertEqual(throttled.status_code, 429)
            auth_mock.assert_not_called()

            # Different username from same IP is not yet blocked (under IP limit=20)
            other_resp = self.client.post(
                reverse("login"),
                {"username": self.staff.username, "password": "Safe-password-!2026"},
                REMOTE_ADDR="10.0.0.5",
                HTTP_X_FORWARDED_FOR="198.51.100.12",
            )
            self.assertEqual(other_resp.status_code, 302)

    def test_sec01_default_trusted_proxy_cidrs_prevents_lan_xff_spoofing(self):
        from ..views import _get_client_ip

        compose_text = (settings.BASE_DIR / "compose.yaml").read_text(encoding="utf-8")
        env_example_text = (settings.BASE_DIR / ".env.example").read_text(encoding="utf-8")
        nginx_text = (settings.BASE_DIR / "deploy" / "nginx.conf").read_text(encoding="utf-8")
        proxy_params_text = (settings.BASE_DIR / "deploy" / "snippets" / "proxy_params.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn("127.0.0.1/32,10.250.10.0/24", compose_text)
        self.assertIn("TRUSTED_PROXY_CIDRS=127.0.0.1/32,10.250.10.0/24", env_example_text)
        self.assertNotIn("172.16.0.0/12", compose_text)
        self.assertNotIn("172.16.0.0/12", env_example_text)
        self.assertNotIn("10.0.0.0/8", compose_text)
        self.assertNotIn("192.168.0.0/16", compose_text)
        self.assertNotIn("10.0.0.0/8", env_example_text)
        self.assertNotIn("192.168.0.0/16", env_example_text)
        self.assertNotIn("$proxy_add_x_forwarded_for", nginx_text)
        self.assertNotIn("$proxy_add_x_forwarded_for", proxy_params_text)
        self.assertIn("include /etc/nginx/snippets/proxy_params.conf;", nginx_text)
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", proxy_params_text)

        factory = RequestFactory()
        with override_settings(TRUSTED_PROXY_CIDRS=["127.0.0.1/32", "172.16.0.0/12"]):
            req = factory.post(
                reverse("login"),
                REMOTE_ADDR="172.18.0.5",
                HTTP_X_FORWARDED_FOR="203.0.113.99, 192.168.1.60",
                HTTP_X_REAL_IP="192.168.1.60",
            )
            self.assertEqual(_get_client_ip(req), "192.168.1.60")

        # Explicit multi-hop trusted proxy chain still resolves rightmost untrusted hop
        with override_settings(TRUSTED_PROXY_CIDRS=["127.0.0.1/32", "172.16.0.0/12", "10.0.0.0/8"]):
            req_multi = factory.post(
                reverse("login"),
                REMOTE_ADDR="172.18.0.5",
                HTTP_X_FORWARDED_FOR="203.0.113.99, 198.51.100.12, 10.0.0.2",
                HTTP_X_REAL_IP="10.0.0.2",
            )
            self.assertEqual(_get_client_ip(req_multi), "198.51.100.12")

    def test_sec01_login_throttle_survives_over_200_unrelated_failures(self):
        with override_settings(TRUSTED_PROXY_CIDRS=["127.0.0.1/32", "172.16.0.0/12"]):
            for _ in range(5):
                self.client.post(
                    reverse("login"),
                    {"username": self.member.username, "password": "wrong"},
                    REMOTE_ADDR="172.18.0.5",
                    HTTP_X_FORWARDED_FOR="198.51.100.90",
                )
            AuditLog.objects.bulk_create(
                [
                    AuditLog(
                        action="login.failure",
                        details={"username": f"flood_{i}", "remote_ip": f"203.0.113.{i % 250}"},
                    )
                    for i in range(205)
                ]
            )
            with patch("library.views.authenticate", return_value=None) as auth_mock:
                resp = self.client.post(
                    reverse("login"),
                    {"username": self.member.username, "password": "Safe-password-!2026"},
                    REMOTE_ADDR="172.18.0.5",
                    HTTP_X_FORWARDED_FOR="198.51.100.90",
                )
            self.assertEqual(resp.status_code, 429)
            auth_mock.assert_not_called()

            # Cross-IP login.success must NOT reset the attacker IP's cooldown
            AuditLog.objects.create(
                actor=self.member,
                action="login.success",
                details={"remote_ip": "198.51.100.91"},
            )
            with patch("library.views.authenticate", return_value=None) as auth_mock:
                still_throttled = self.client.post(
                    reverse("login"),
                    {"username": self.member.username.upper(), "password": "Safe-password-!2026"},
                    REMOTE_ADDR="172.18.0.5",
                    HTTP_X_FORWARDED_FOR="198.51.100.90",
                )
            self.assertEqual(still_throttled.status_code, 429)
            auth_mock.assert_not_called()

            # Same-IP case-insensitive login.success resets consecutive failures even with >200 flood rows
            AuditLog.objects.create(
                actor=self.member,
                action="login.success",
                details={"remote_ip": "198.51.100.90"},
            )
            resp_after_success = self.client.post(
                reverse("login"),
                {"username": self.member.username.upper(), "password": "wrong"},
                REMOTE_ADDR="172.18.0.5",
                HTTP_X_FORWARDED_FOR="198.51.100.90",
            )
            self.assertEqual(resp_after_success.status_code, 200)

    def test_sec02_sensitive_endpoints_have_no_store_headers(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            material = Material.objects.create(title="私密文档", uploaded_by=self.member)
            material.groups.add(self.active_group)
            version = create_version(
                material=material,
                uploaded_file=SimpleUploadedFile("secret.pdf", b"%PDF-1.4\nbody"),
                user=self.member,
                version_number=1,
            )
            material.current_version = version
            material.save()

            self.client.force_login(self.superuser)
            for name, kwargs in (
                ("download_material", {"material_id": material.pk}),
                ("preview_content", {"material_id": material.pk}),
                ("preview_material", {"material_id": material.pk}),
                ("material_detail", {"material_id": material.pk}),
                ("recycle_bin", {}),
                ("system_status", {}),
                ("management_home", {}),
                ("manage_groups", {}),
                ("manage_collections", {}),
                ("manage_categories", {}),
                ("manage_journals", {}),
            ):
                resp = self.client.get(reverse(name, kwargs=kwargs))
                self.assertEqual(resp.status_code, 200, msg=name)
                self.assertIn("no-store", resp.headers.get("Cache-Control", ""), msg=name)
                if name in {"download_material", "preview_content"}:
                    self.assertIn("private", resp.headers.get("Cache-Control", ""), msg=name)
                if getattr(resp, "streaming", False):
                    b"".join(resp.streaming_content)

    def test_sec03_and_f06_debug_default_and_libreoffice_flags(self):
        # Verify DJANGO_DEBUG defaults to "0" in config.settings logic
        from config import settings as project_settings

        self.assertFalse(project_settings.DEBUG)
        self.assertIn("security.W019", project_settings.SILENCED_SYSTEM_CHECKS)

        from library.tasks import _create_docx_preview

        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            material = Material.objects.create(title="Docx", uploaded_by=self.member)
            material.groups.add(self.active_group)
            version = create_version(
                material=material,
                uploaded_file=SimpleUploadedFile("doc.docx", b"fake"),
                user=self.member,
                version_number=1,
            )
            src = Path(directory) / "src.docx"
            src.write_bytes(b"fake")

            def fake_run(cmd, **kwargs):
                outdir = Path(cmd[cmd.index("--outdir") + 1])
                (outdir / "source.pdf").write_bytes(b"%PDF-1.4\nok")
                return SimpleNamespace(returncode=0)

            with patch("library.tasks.subprocess.run", side_effect=fake_run) as run_mock:
                _create_docx_preview(version, src)
            cmd = run_mock.call_args.args[0]
            for flag in ("--headless", "--nologo", "--nodefault", "--norestore", "--nolockcheck"):
                self.assertIn(flag, cmd)
            self.assertIn("HOME", run_mock.call_args.kwargs["env"])


class M1DataCorrectnessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.staff = users.objects.create_user("data-staff", password="Safe-password-!2026", is_staff=True)
        cls.manager = users.objects.create_user("data-manager", password="Safe-password-!2026")
        cls.other_manager = users.objects.create_user("data-other", password="Safe-password-!2026")
        cls.g1 = ArchiveGroup.objects.create(name="分组一")
        cls.g2 = ArchiveGroup.objects.create(name="分组二")
        cls.g1.members.add(cls.manager)
        cls.g1.managers.add(cls.manager)
        cls.g2.members.add(cls.other_manager)
        cls.g2.managers.add(cls.other_manager)
        UserAccountState.objects.create(user=cls.staff, must_change_password=False)
        UserAccountState.objects.create(user=cls.manager, must_change_password=False)
        UserAccountState.objects.create(user=cls.other_manager, must_change_password=False)

    def test_be01_manage_collections_staff_removal_and_manager_unmanaged_preservation(self):
        collection = MaterialCollection.objects.create(name="跨组集合", created_by=self.manager)
        collection.groups.add(self.g1, self.g2)

        # Non-staff manager edits collection without TypeError, preserves g2 even if unchecking g1
        self.client.force_login(self.manager)
        edit_url = reverse("edit_collection", args=[collection.pk])
        self.assertEqual(self.client.get(edit_url).status_code, 200)
        resp = self.client.post(edit_url, {"name": "仅保留乙组", "description": "", "groups": []})
        self.assertRedirects(resp, reverse("manage_collections"))
        collection.refresh_from_db()
        self.assertSetEqual(set(collection.groups.all()), {self.g2})

        # Staff user (not in group.managers) can remove g2 and set only g1
        self.client.force_login(self.staff)
        resp = self.client.post(edit_url, {"name": "管理员调整", "description": "", "groups": [self.g1.pk]})
        self.assertRedirects(resp, reverse("manage_collections"))
        collection.refresh_from_db()
        self.assertSetEqual(set(collection.groups.all()), {self.g1})

    def test_be03_edit_material_preserves_deactivated_category_and_journal(self):
        cat = MaterialCategory.objects.create(name="历史分类", is_active=False)
        journal = Journal.objects.create(name="Historical Journal", is_active=False)
        material = Material.objects.create(
            title="历史论文",
            category=cat,
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.manager,
        )
        material.groups.add(self.g1)
        PublicationMetadata.objects.create(
            material=material, journal=journal, journal_name=journal.name, publication_year=2020
        )

        self.client.force_login(self.manager)
        get_resp = self.client.get(reverse("edit_material", args=[material.pk]))
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn(journal, list(get_resp.context["journals"]))
        self.assertIn(cat, list(get_resp.context["form"].fields["category"].queryset))
        self.assertIn(journal, list(get_resp.context["form"].fields["journal"].queryset))

        post_resp = self.client.post(
            reverse("edit_material", args=[material.pk]),
            {
                "record_type": "publication",
                "title": "历史论文-修订",
                "category": cat.pk,
                "journal": journal.pk,
                "journal_name": journal.name,
                "publication_year": "2020",
                "groups": [self.g1.pk],
            },
        )
        self.assertRedirects(post_resp, reverse("material_detail", args=[material.pk]))
        material.refresh_from_db()
        self.assertEqual(material.category_id, cat.pk)
        self.assertEqual(material.publication.journal_id, journal.pk)

    def test_be05_f11_be08_upload_validation_truncation_fallback_and_backslash(self):
        self.client.force_login(self.manager)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            # Invalid per-file document_date -> HTTP 200 form error, zero UploadBatch created
            for bad_date in ("2024-02-31", "not-a-date"):
                resp = self.client.post(
                    reverse("upload"),
                    {
                        "record_type": "material",
                        "groups": [self.g1.pk],
                        "file_0_document_date": bad_date,
                        "files": SimpleUploadedFile("a.txt", b"hello"),
                    },
                )
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(UploadBatch.objects.exists())

            # Empty file_0_title falls back to shared title; long per-file title/tags sliced; backslash normalized
            with patch("library.views._enqueue_processing"):
                resp = self.client.post(
                    reverse("upload"),
                    {
                        "record_type": "material",
                        "title": "Shared Fallback Title",
                        "tags": "shared",
                        "groups": [self.g1.pk],
                        "file_0_title": "",
                        "file_0_tags": "tag," * 150,
                        "files": SimpleUploadedFile(r"C:\Users\alice\win_report.txt", b"win bytes"),
                    },
                )
            self.assertEqual(resp.status_code, 302)
            mat = Material.objects.get()
            self.assertEqual(mat.title, "Shared Fallback Title")
            self.assertEqual(len(mat.tags), 500)
            self.assertEqual(mat.current_version.original_name, "win_report.txt")

            # Over-length per-file title (>255) is safely sliced to 255
            with patch("library.views._enqueue_processing"):
                resp2 = self.client.post(
                    reverse("upload"),
                    {
                        "record_type": "material",
                        "title": "",
                        "groups": [self.g1.pk],
                        "file_0_title": "T" * 300,
                        "files": SimpleUploadedFile("long.txt", b"long title bytes"),
                    },
                )
            self.assertEqual(resp2.status_code, 302)
            mat_long = Material.objects.exclude(pk=mat.pk).get()
            self.assertEqual(len(mat_long.title), 255)
            self.assertEqual(mat_long.title, "T" * 255)

            # Verify tasks.py persists content_type when entering PROCESSING
            from ..tasks import process_version

            version = mat.current_version
            with patch("library.tasks.Path.open", side_effect=OSError("stop mid-flight")):
                process_version(version.pk)
            version.refresh_from_db()
            self.assertEqual(version.content_type, "application/octet-stream")


class M1ConcurrencyLimitsReliabilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.staff = users.objects.create_user("rel-staff", password="Safe-password-!2026", is_staff=True)
        cls.alice = users.objects.create_user("rel-alice", password="Safe-password-!2026")
        cls.group = ArchiveGroup.objects.create(name="可靠性组")
        cls.group.members.add(cls.alice)
        cls.folder = create_folder(cls.group, None, "根目录", cls.alice)
        UserAccountState.objects.create(user=cls.staff, must_change_password=False)
        UserAccountState.objects.create(user=cls.alice, must_change_password=False)

    def test_f01_150_file_upload_succeeds_and_over_cap_renders_form_error(self):
        self.client.force_login(self.alice)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            files = [SimpleUploadedFile(f"f_{i}.txt", f"body-{i}".encode()) for i in range(150)]
            with patch("library.views._enqueue_processing"):
                resp = self.client.post(
                    reverse("upload"),
                    {"record_type": "material", "groups": [self.group.pk], "files": files},
                )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(Material.objects.count(), 150)

            with override_settings(MAX_UPLOAD_FILES=3):
                for field_name in ("files", "directory_files"):
                    over_files = [SimpleUploadedFile(f"o_{i}.txt", b"x") for i in range(4)]
                    resp = self.client.post(
                        reverse("upload"),
                        {"record_type": "material", "groups": [self.group.pk], field_name: over_files},
                    )
                    self.assertEqual(resp.status_code, 200)
                    self.assertContains(resp, "单次最多上传 3 个文件")

    def test_f03_get_or_create_folder_recovers_from_integrity_error_race(self):
        orig_filter = Folder.objects.filter
        race_injected = False
        group, parent_folder, user = self.group, self.folder, self.alice

        class EmptyFirstWrapper:
            def __init__(self, qs):
                self._qs = qs

            def first(self):
                nonlocal race_injected
                if not race_injected:
                    race_injected = True
                    Folder.objects.create(group=group, parent=parent_folder, name="并发目录", created_by=user)
                    return None
                return self._qs.first()

            def __getattr__(self, name):
                return getattr(self._qs, name)

        def fake_select_for_update():
            class RaceQS:
                def filter(inner_self, **kwargs):
                    qs = orig_filter(**kwargs)
                    if kwargs.get("normalized_name") == "并发目录".casefold():
                        return EmptyFirstWrapper(qs)
                    return qs

            return RaceQS()

        with patch.object(Folder.objects, "select_for_update", side_effect=fake_select_for_update):
            folder, created = get_or_create_folder(self.group, self.folder, "并发目录", self.alice)
        self.assertFalse(created)
        self.assertEqual(folder.name, "并发目录")

    def test_be04_edit_material_preserves_concurrent_current_version(self):
        self.client.force_login(self.alice)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat = Material.objects.create(title="原始标题", uploaded_by=self.alice, folder=self.folder)
            mat.groups.add(self.group)
            v1 = create_version(
                material=mat, uploaded_file=SimpleUploadedFile("v1.txt", b"v1"), user=self.alice, version_number=1
            )
            mat.current_version = v1
            mat.save()

            v2 = create_version(
                material=mat, uploaded_file=SimpleUploadedFile("v2.txt", b"v2"), user=self.alice, version_number=2
            )

            orig_save = Material.save

            def simulate_concurrent_replace(instance, *args, **kwargs):
                if instance.pk == mat.pk and "title" in (kwargs.get("update_fields") or []):
                    Material.objects.filter(pk=mat.pk).update(current_version=v2)
                return orig_save(instance, *args, **kwargs)

            with patch.object(Material, "save", autospec=True, side_effect=simulate_concurrent_replace):
                resp = self.client.post(
                    reverse("edit_material", args=[mat.pk]),
                    {"record_type": "material", "title": "新标题", "groups": [self.group.pk]},
                )
            self.assertEqual(resp.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.title, "新标题")
            self.assertEqual(mat.current_version_id, v2.pk)

    def test_rel01_download_missing_blob_redirects_cleanly_without_audit(self):
        self.client.force_login(self.alice)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat = Material.objects.create(title="缺失文件", uploaded_by=self.alice, folder=self.folder)
            mat.groups.add(self.group)
            v1 = create_version(
                material=mat, uploaded_file=SimpleUploadedFile("gone.txt", b"bye"), user=self.alice, version_number=1
            )
            mat.current_version = v1
            mat.save()
            (Path(directory) / v1.original_file.name).unlink()

            resp = self.client.get(reverse("download_material", args=[mat.pk]))
            self.assertRedirects(resp, reverse("material_detail", args=[mat.pk]), fetch_redirect_response=False)
            self.assertFalse(AuditLog.objects.filter(action="material.download").exists())

    def test_rel02_rollback_blob_cleanup_deletes_new_blob_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            existing_mat = Material.objects.create(title="已存在", uploaded_by=self.alice)
            existing_mat.groups.add(self.group)
            existing_ver = create_version(
                material=existing_mat,
                uploaded_file=SimpleUploadedFile("dup.txt", b"shared-bytes"),
                user=self.alice,
                version_number=1,
            )
            existing_path = Path(directory) / existing_ver.original_file.name
            self.assertTrue(existing_path.exists())

            # Failure after creating a NEW unique blob -> blob is deleted on rollback
            with self.assertRaises(RuntimeError):
                from django.db import transaction

                with rollback_blob_cleanup(), transaction.atomic():
                    m2 = Material.objects.create(title="失败新文件", uploaded_by=self.alice)
                    v_new = create_version(
                        material=m2,
                        uploaded_file=SimpleUploadedFile("unique.txt", b"unique-orphan-bytes"),
                        user=self.alice,
                        version_number=1,
                    )
                    new_path = Path(directory) / v_new.original_file.name
                    self.assertTrue(new_path.exists())
                    raise RuntimeError("boom after create_version")
            self.assertFalse(new_path.exists())

            # Failure reusing an EXISTING StoredFile -> shared blob MUST stay on disk!
            with self.assertRaises(RuntimeError):
                with rollback_blob_cleanup(), transaction.atomic():
                    m3 = Material.objects.create(title="失败复用", uploaded_by=self.alice)
                    create_version(
                        material=m3,
                        uploaded_file=SimpleUploadedFile("dup2.txt", b"shared-bytes"),
                        user=self.alice,
                        version_number=1,
                    )
                    raise RuntimeError("boom reusing existing")
            self.assertTrue(existing_path.exists())

    def test_be07_retry_processing_stuck_pending_processing_and_batch_item_sync(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            batch = UploadBatch.objects.create(created_by=self.alice, title="批")
            mat = Material.objects.create(title="卡住任务", uploaded_by=self.alice, upload_batch=batch)
            mat.groups.add(self.group)
            ver = create_version(
                material=mat, uploaded_file=SimpleUploadedFile("stuck.txt", b"abc"), user=self.alice, version_number=1
            )
            ver.status = MaterialVersion.Status.PROCESSING
            ver.error_message = "old error"
            ver.save()
            mat.current_version = ver
            mat.save()
            item = UploadBatchItem.objects.create(
                batch=batch,
                material=mat,
                original_name="stuck.txt",
                status=MaterialVersion.Status.FAILED,
                error_message="old",
            )

            # Fresh processing version cannot be retried by regular owner
            self.client.force_login(self.alice)
            detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
            self.assertFalse(detail_resp.context["versions"][0].can_retry)
            with patch("library.views._enqueue_processing") as enq, self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("retry_processing", args=[mat.pk, ver.pk]))
            enq.assert_not_called()

            # Staff can retry stuck PROCESSING version; UploadBatchItem resets to PENDING
            self.client.force_login(self.staff)
            detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
            self.assertTrue(detail_resp.context["versions"][0].can_retry)
            with patch("library.views._enqueue_processing") as enq, self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("retry_processing", args=[mat.pk, ver.pk]))
            enq.assert_called_once_with(ver.pk)
            ver.refresh_from_db()
            item.refresh_from_db()
            self.assertEqual(ver.status, MaterialVersion.Status.PENDING)
            self.assertEqual(item.status, MaterialVersion.Status.PENDING)
            self.assertEqual(item.error_message, "")

            # Stale (>10 min) PENDING version can be retried by regular owner
            MaterialVersion.objects.filter(pk=ver.pk).update(created_at=timezone.now() - timedelta(minutes=15))
            self.client.force_login(self.alice)
            detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
            self.assertTrue(detail_resp.context["versions"][0].can_retry)

    def test_be04_batch_folders_recomputes_descendants_inside_lock(self):
        # 1) Concurrent child folder + material created before ArchiveGroup lock on batch delete
        root_del = create_folder(self.group, None, "并发删根", self.alice)
        race_injected = False
        orig_select_for_update = ArchiveGroup.objects.select_for_update

        def inject_child_before_lock():
            nonlocal race_injected
            if not race_injected:
                race_injected = True
                child_new = Folder.objects.create(
                    group=self.group, parent=root_del, name="并发新子目录", created_by=self.alice
                )
                mat_new = Material.objects.create(title="并发子目录资料", uploaded_by=self.alice, folder=child_new)
                mat_new.groups.add(self.group)
            return orig_select_for_update()

        self.client.force_login(self.alice)
        with patch.object(ArchiveGroup.objects, "select_for_update", side_effect=inject_child_before_lock):
            resp = self.client.post(
                reverse("batch_folders"),
                {"folders": [root_del.pk], "operation": "delete", "confirmed": "yes"},
            )
        self.assertEqual(resp.status_code, 302)
        root_del.refresh_from_db()
        child_new = Folder.objects.get(name="并发新子目录")
        mat_new = Material.objects.get(title="并发子目录资料")
        self.assertIsNotNone(root_del.deleted_at)
        self.assertIsNotNone(child_new.deleted_at)
        self.assertIsNotNone(mat_new.deleted_at)

        # 2) Concurrent child material owned by another user created before lock blocks non-admin delete
        root_perm = create_folder(self.group, None, "并发权限根", self.alice)
        perm_race_injected = False

        def inject_foreign_material_before_lock():
            nonlocal perm_race_injected
            if not perm_race_injected:
                perm_race_injected = True
                child_other = Folder.objects.create(
                    group=self.group, parent=root_perm, name="他人资料目录", created_by=self.alice
                )
                foreign = Material.objects.create(title="他人资料", uploaded_by=self.staff, folder=child_other)
                foreign.groups.add(self.group)
            return orig_select_for_update()

        with patch.object(ArchiveGroup.objects, "select_for_update", side_effect=inject_foreign_material_before_lock):
            resp_perm = self.client.post(
                reverse("batch_folders"),
                {"folders": [root_perm.pk], "operation": "delete", "confirmed": "yes"},
            )
        self.assertEqual(resp_perm.status_code, 404)
        root_perm.refresh_from_db()
        self.assertIsNone(root_perm.deleted_at)

        # 3) Concurrent move of target inside root before ArchiveGroup lock prevents cycle
        root_move = create_folder(self.group, None, "并发移根", self.alice)
        target_move = create_folder(self.group, None, "并发目标", self.alice)
        move_race_injected = False

        def inject_cycle_before_lock():
            nonlocal move_race_injected
            if not move_race_injected:
                move_race_injected = True
                Folder.objects.filter(pk=target_move.pk).update(parent=root_move)
            return orig_select_for_update()

        with patch.object(ArchiveGroup.objects, "select_for_update", side_effect=inject_cycle_before_lock):
            resp_move = self.client.post(
                reverse("batch_folders"),
                {"folders": [root_move.pk], "operation": "move", "parent": target_move.pk, "confirmed": "yes"},
            )
        self.assertEqual(resp_move.status_code, 200)
        self.assertContains(resp_move, "不能移动到所选文件夹或其子目录")
        root_move.refresh_from_db()
        self.assertIsNone(root_move.parent_id)

    def test_be04_folder_action_move_rechecks_concurrent_target_group_change(self):
        other_group = ArchiveGroup.objects.create(name="另一组")
        source = create_folder(self.group, None, "源目录", self.staff)
        target = create_folder(self.group, None, "同组目标", self.staff)
        race_injected = False
        orig_select_for_update = ArchiveGroup.objects.select_for_update

        def move_target_to_other_group():
            nonlocal race_injected
            if not race_injected:
                race_injected = True
                Folder.objects.filter(pk=target.pk).update(group=other_group)
            return orig_select_for_update()

        self.client.force_login(self.staff)
        with patch.object(ArchiveGroup.objects, "select_for_update", side_effect=move_target_to_other_group):
            resp = self.client.post(
                reverse("folder_move", args=[self.group.pk, source.pk]),
                {"parent": target.pk},
            )
        self.assertEqual(resp.status_code, 404)
        source.refresh_from_db()
        self.assertEqual(source.group_id, self.group.pk)
        self.assertIsNone(source.parent_id)


class M1PerformanceSearchOpsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.admin = users.objects.create_superuser("perf-admin", password="Safe-password-!2026")
        cls.alice = users.objects.create_user(
            "perf-alice", password="Safe-password-!2026", first_name="伟", last_name="李"
        )
        cls.group = ArchiveGroup.objects.create(name="性能组")
        cls.group.members.add(cls.alice)
        cls.category = MaterialCategory.objects.create(name="数据集")
        cls.collection = MaterialCollection.objects.create(name="集合A", created_by=cls.alice)
        cls.collection.groups.add(cls.group)
        UserAccountState.objects.create(user=cls.admin, must_change_password=False)
        UserAccountState.objects.create(user=cls.alice, must_change_password=False)

    def test_perf01_home_manage_and_batch_folders_query_counts(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            # Build depth-5 folder tree and 25 materials
            parent = None
            folders = []
            for depth in range(5):
                parent = create_folder(self.group, parent, f"层级{depth}", self.alice)
                folders.append(parent)
            materials = []
            for i in range(25):
                mat = Material.objects.create(
                    title=f"样本资料-{i}",
                    uploaded_by=self.alice,
                    folder=folders[i % len(folders)],
                    category=self.category,
                    document_date=date(2025, 1, 1 + (i % 20)) if i % 3 else None,
                )
                mat.groups.add(self.group)
                mat.collections.add(self.collection)
                ver = create_version(
                    material=mat,
                    uploaded_file=SimpleUploadedFile(f"f{i}.txt", f"body{i}".encode()),
                    user=self.alice,
                    version_number=1,
                )
                mat.current_version = ver
                mat.save()
                materials.append(mat)

            self.client.force_login(self.alice)
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(reverse("home"))
            self.assertEqual(resp.status_code, 200)
            self.assertLessEqual(len(ctx), 20, msg=f"home DB queries={len(ctx)}")

            # Mocked Meilisearch 25-hit path with group + collection filter
            hits = [{"id": m.pk} for m in materials]
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"hits": hits}
            mock_resp.raise_for_status.return_value = None
            with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=mock_resp):
                with CaptureQueriesContext(connection) as ctx_meili:
                    resp = self.client.get(
                        reverse("home"),
                        {"q": "样本", "group": str(self.group.pk), "collection": str(self.collection.pk)},
                    )
            self.assertEqual(resp.status_code, 200)
            self.assertLessEqual(len(ctx_meili), 25, msg=f"home Meili queries={len(ctx_meili)}")

            # manage_users & manage_groups O(1) queries
            users = get_user_model()
            for i in range(10):
                u = users.objects.create_user(f"u-{i}", password="Safe-password-!2026")
                u.archive_groups.add(self.group)
                g = ArchiveGroup.objects.create(name=f"组-{i}")
                g.members.add(u)
                g.managers.add(u)

            self.client.force_login(self.admin)
            with CaptureQueriesContext(connection) as ctx_users:
                u_resp = self.client.get(reverse("manage_users"))
            self.assertEqual(u_resp.status_code, 200)
            self.assertLessEqual(len(ctx_users), 10)

            with CaptureQueriesContext(connection) as ctx_groups:
                g_resp = self.client.get(reverse("manage_groups"))
            self.assertEqual(g_resp.status_code, 200)
            self.assertLessEqual(len(ctx_groups), 10)

            # batch_folders across depth-5 tree
            with CaptureQueriesContext(connection) as ctx_batch:
                b_resp = self.client.post(
                    reverse("batch_folders"),
                    {"folders": [f.pk for f in folders], "operation": "move"},
                )
            self.assertEqual(b_resp.status_code, 200)
            self.assertLessEqual(len(ctx_batch), 12)

    def test_perf02_batch_indexing_uses_single_chunked_put_or_rq(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(MEDIA_ROOT=Path(directory), MEILI_ENABLED=True),
        ):
            items = []
            for i in range(3):
                mat = Material.objects.create(title=f"批量索引-{i}", uploaded_by=self.alice)
                mat.groups.add(self.group)
                mat.collections.add(self.collection)
                ver = create_version(
                    material=mat,
                    uploaded_file=SimpleUploadedFile(f"b{i}.txt", f"b{i}".encode()),
                    user=self.alice,
                    version_number=1,
                )
                mat.current_version = ver
                mat.save()
                items.append(mat)

            with patch("library.search.ensure_index"), patch("library.search.requests.put") as put_mock:
                self.client.force_login(self.alice)
                with self.captureOnCommitCallbacks(execute=True):
                    self.client.post(
                        reverse("bulk_materials"),
                        {
                            "materials": [m.pk for m in items],
                            "action": "category",
                            "target": self.category.pk,
                            "confirmed": "yes",
                        },
                    )
                self.assertEqual(put_mock.call_count, 1)
                sent_docs = put_mock.call_args.kwargs.get("json") or json.loads(
                    put_mock.call_args.kwargs["data"].decode("utf-8")
                )
                self.assertEqual(len(sent_docs), 3)

            # Async mode dispatches to "search" RQ queue when configured, with default-queue fallback
            search_queue_mock = MagicMock()
            with (
                override_settings(DEV_SYNC_FILE_PROCESSING=False, RQ_QUEUES={"default": {}, "search": {}}),
                patch("django_rq.get_queue", return_value=search_queue_mock) as get_q_mock,
            ):
                from ..search import enqueue_index_versions

                enqueue_index_versions([m.current_version_id for m in items])
                get_q_mock.assert_called_once_with("search")
                search_queue_mock.enqueue.assert_called_once()
                self.assertEqual(search_queue_mock.enqueue.call_args.args[0], "library.tasks.index_versions_task")

            with (
                override_settings(DEV_SYNC_FILE_PROCESSING=False, RQ_QUEUES={"default": {}}),
                patch("django_rq.enqueue") as rq_mock,
            ):
                enqueue_index_versions([m.current_version_id for m in items])
                rq_mock.assert_called_once()
                self.assertEqual(rq_mock.call_args.args[0], "library.tasks.index_versions_task")

    def test_perf03_be06_f04_search_parity_nulls_last_and_year_filter(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            # Group-less admin record
            admin_only = Material.objects.create(title="管理员无组资料", uploaded_by=self.admin)
            v_adm = create_version(
                material=admin_only,
                uploaded_file=SimpleUploadedFile("adm.txt", b"adm"),
                user=self.admin,
                version_number=1,
            )
            admin_only.current_version = v_adm
            admin_only.save()
            self.assertIn(admin_only, list(search_materials(self.admin, "无组资料")))
            with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post") as post_mock:
                post_mock.return_value.json.return_value = {"hits": [{"id": admin_only.pk}]}
                post_mock.return_value.raise_for_status.return_value = None
                hits = search_materials(self.admin, "无组资料")
                self.assertEqual(hits, [admin_only])
                self.assertEqual(post_mock.call_args.kwargs["json"]["filter"], "is_deleted = false")

            # Toggled record_type=material with preserved PublicationMetadata must NOT leak in pub filters/sort
            toggled = Material.objects.create(
                title="普通资料含残留书目",
                uploaded_by=self.alice,
                record_type=Material.RecordType.MATERIAL,
                document_date=None,
            )
            toggled.groups.add(self.group)
            PublicationMetadata.objects.create(
                material=toggled, authors="GhostAuthor", publication_year=2022, publication_date=date(2022, 5, 1)
            )
            vt = create_version(
                material=toggled, uploaded_file=SimpleUploadedFile("t.txt", b"t"), user=self.alice, version_number=1
            )
            toggled.current_version = vt
            toggled.save()

            dated_mat = Material.objects.create(
                title="有日期资料", uploaded_by=self.alice, document_date=date(2024, 6, 1)
            )
            dated_mat.groups.add(self.group)
            vd = create_version(
                material=dated_mat, uploaded_file=SimpleUploadedFile("d.txt", b"d"), user=self.alice, version_number=1
            )
            dated_mat.current_version = vd
            dated_mat.save()

            pub_date_only = Material.objects.create(
                title="仅发表日期成果", uploaded_by=self.alice, record_type=Material.RecordType.PUBLICATION
            )
            pub_date_only.groups.add(self.group)
            PublicationMetadata.objects.create(
                material=pub_date_only, publication_date=date(2023, 8, 15), publication_year=None
            )
            vp = create_version(
                material=pub_date_only,
                uploaded_file=SimpleUploadedFile("p.txt", b"p"),
                user=self.alice,
                version_number=1,
            )
            pub_date_only.current_version = vp
            pub_date_only.save()

            # Check search_document document_date=None for undated
            doc_toggled = search_document(vt)
            self.assertIsNone(doc_toggled["document_date"])
            self.assertEqual(search_document(vp)["document_date"], "2023-08-15")

            self.client.force_login(self.alice)
            # Nulls last on both -document_date and document_date (ORM path)
            desc_resp = self.client.get(reverse("home"), {"sort": "-document_date"})
            desc_ids = [m.pk for m in desc_resp.context["page_obj"]]
            self.assertEqual(desc_ids, [dated_mat.pk, pub_date_only.pk, toggled.pk])

            asc_resp = self.client.get(reverse("home"), {"sort": "document_date"})
            asc_ids = [m.pk for m in asc_resp.context["page_obj"]]
            self.assertEqual(asc_ids, [pub_date_only.pk, dated_mat.pk, toggled.pk])

            # Nulls last on list path
            with patch("library.views.search_materials", return_value=[toggled, pub_date_only, dated_mat]):
                list_desc = self.client.get(reverse("home"), {"q": "x", "sort": "-document_date"})
                self.assertEqual(
                    [m.pk for m in list_desc.context["page_obj"]], [dated_mat.pk, pub_date_only.pk, toggled.pk]
                )

            # DB fallback author/year filter does NOT match toggled record_type=material
            self.assertEqual(
                self.client.get(reverse("home"), {"author": "GhostAuthor"}).context["page_obj"].paginator.count, 0
            )
            self.assertEqual(self.client.get(reverse("home"), {"year": "2022"}).context["page_obj"].paginator.count, 0)

            # F-04 unified year filter matches publication_date__year when publication_year is None
            home_year = self.client.get(reverse("home"), {"year": "2023"})
            self.assertEqual([m.pk for m in home_year.context["page_obj"]], [pub_date_only.pk])
            pubs_year = self.client.get(reverse("publications"), {"year": "2023"})
            self.assertEqual([m.pk for m in pubs_year.context["page_obj"]], [pub_date_only.pk])

    def test_ops01_health_system_status_and_m2_helpers(self):
        # /health/ DB check OK & 503 on error
        ok_health = self.client.get(reverse("health"))
        self.assertEqual(ok_health.status_code, 200)
        self.assertEqual(ok_health.json(), {"status": "ok", "database": "ok"})

        with patch("library.views.connections") as conn_mock:
            conn_mock.__getitem__.return_value.cursor.side_effect = RuntimeError("db credentials secret://pw")
            fail_health = self.client.get(reverse("health"))
        self.assertEqual(fail_health.status_code, 503)
        self.assertEqual(fail_health.json(), {"status": "error", "database": "unavailable"})

        # /system/ distinguishes MEILI_ENABLED=0 vs unreachable and async Redis/RQ worker count
        self.client.force_login(self.admin)
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(DATA_ROOT=Path(directory), MEILI_ENABLED=False, DEV_SYNC_FILE_PROCESSING=True),
        ):
            sys_resp = self.client.get(reverse("system_status"))
            self.assertContains(sys_resp, "未启用（使用数据库检索）")
            self.assertContains(sys_resp, "同步处理模式")

        import requests

        fake_conn = MagicMock()
        fake_conn.ping.return_value = True
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(DATA_ROOT=Path(directory), MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=False),
            patch("requests.get", side_effect=requests.ConnectionError("down")),
            patch("redis.from_url", return_value=fake_conn),
            patch("rq.Worker.all", return_value=[object(), object()]),
        ):
            sys_resp = self.client.get(reverse("system_status"))
            self.assertContains(sys_resp, "连接异常（已切换至数据库检索）")
            self.assertContains(sys_resp, "Redis 连接正常 · 2 个在线 Worker")

        # M2 template helpers: can_preview, display_name, split_tags, must_change_password
        tpl = Template(
            "{% load library_extras %}{{ u|display_name }}|{{ en|display_name }}|{{ blank|display_name }}|{{ row|display_name }}|{% for t in tags|split_tags %}[{{ t }}]{% endfor %}"
        )
        rendered = tpl.render(
            Context(
                {
                    "u": self.alice,
                    "en": SimpleNamespace(first_name="Ada", last_name="Lovelace", username="ada"),
                    "blank": SimpleNamespace(first_name="", last_name="", username="only_user"),
                    "row": {
                        "uploaded_by__first_name": "明",
                        "uploaded_by__last_name": "陈",
                        "uploaded_by__username": "cm",
                    },
                    "tags": "a, b， c ,, ",
                }
            )
        )
        self.assertEqual(rendered, "李伟|Ada Lovelace|only_user|陈明|[a][b][c]")

        # can_preview on material_detail and filter
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat = Material.objects.create(title="预览测试", uploaded_by=self.alice)
            mat.groups.add(self.group)
            bin_ver = create_version(
                material=mat,
                uploaded_file=SimpleUploadedFile("archive.bin", b"\x00\x01\x02"),
                user=self.alice,
                version_number=1,
            )
            mat.current_version = bin_ver
            mat.save()
            detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
            self.assertFalse(detail_resp.context["can_preview"])
            self.assertFalse(detail_resp.context["versions"][0].can_preview)

            pdf_ver = create_version(
                material=mat,
                uploaded_file=SimpleUploadedFile("doc.pdf", b"%PDF-1.4"),
                user=self.alice,
                version_number=2,
            )
            mat.current_version = pdf_ver
            mat.save()
            detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
            self.assertTrue(detail_resp.context["can_preview"])

        # must_change_password context flag
        UserAccountState.objects.filter(user=self.alice).update(must_change_password=True)
        self.client.force_login(self.alice)
        pw_resp = self.client.get(reverse("first_password_change"))
        self.assertTrue(pw_resp.context["must_change_password"])

    def test_perf03_meilisearch_extension_filter_injection_blocked(self):
        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(MEDIA_ROOT=Path(directory), MEILI_ENABLED=True),
        ):
            mat = Material.objects.create(title="test doc", uploaded_by=self.alice)
            mat.groups.add(self.group)
            ver = create_version(
                material=mat,
                uploaded_file=SimpleUploadedFile("test.pdf", b"%PDF-1.4"),
                user=self.alice,
                version_number=1,
            )
            mat.current_version = ver
            mat.save()

            self.client.force_login(self.alice)
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"hits": [{"id": mat.pk}]}
            mock_resp.raise_for_status.return_value = None

            for malicious_type in ('pdf" OR "a"="a', 'pdf" OR is_deleted = true', "pdf\\"):
                with patch("library.search.requests.post", return_value=mock_resp) as post_mock:
                    resp = self.client.get(reverse("home"), {"q": "test", "type": malicious_type})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.context["page_obj"].paginator.count, 0)
                filter_expr = post_mock.call_args.kwargs["json"]["filter"]
                self.assertNotIn("extension =", filter_expr)
                self.assertNotIn('"a"="a"', filter_expr)
                self.assertNotIn("\\", filter_expr)

            # Safe extension still pushes down to Meilisearch
            with patch("library.search.requests.post", return_value=mock_resp) as post_mock:
                ok_resp = self.client.get(reverse("home"), {"q": "test", "type": "pdf"})
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.context["page_obj"].paginator.count, 1)
            self.assertIn('extension = ".pdf"', post_mock.call_args.kwargs["json"]["filter"])

    def test_unicode_isdigit_params_do_not_raise_value_error(self):
        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        self.client.force_login(self.alice)
        for bad in ("\u00b2", "\u0663"):  # '²', '٣'
            home_resp = self.client.get(
                reverse("home"),
                {
                    "q": bad,
                    "folder": bad,
                    "category": bad,
                    "group": bad,
                    "uploader": bad,
                    "collection": bad,
                    "year": bad,
                },
            )
            self.assertEqual(home_resp.status_code, 200)
            pub_resp = self.client.get(reverse("publications"), {"year": bad, "group": bad})
            self.assertEqual(pub_resp.status_code, 200)
            self.assertEqual(self.client.get(reverse("upload"), {"folder": bad}).status_code, 404)
            self.assertEqual(self.client.post(reverse("bulk_materials"), {"materials": [bad]}).status_code, 302)
            self.assertEqual(self.client.post(reverse("batch_folders"), {"folders": [bad]}).status_code, 302)

    def test_item_document_date_missing_publication_metadata_matches_orm_nulls_last(self):
        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            pub_no_meta = Material.objects.create(
                title="缺书目行成果",
                uploaded_by=self.alice,
                record_type=Material.RecordType.PUBLICATION,
                document_date=date(2020, 1, 1),
            )
            pub_no_meta.groups.add(self.group)
            dated = Material.objects.create(
                title="普通日期资料",
                uploaded_by=self.alice,
                record_type=Material.RecordType.MATERIAL,
                document_date=date(2024, 6, 1),
            )
            dated.groups.add(self.group)

            self.client.force_login(self.alice)
            orm_resp = self.client.get(reverse("home"), {"sort": "-document_date"})
            self.assertEqual([m.pk for m in orm_resp.context["page_obj"]], [dated.pk, pub_no_meta.pk])

            with patch("library.views.search_materials", return_value=[pub_no_meta, dated]):
                list_resp = self.client.get(reverse("home"), {"q": "x", "sort": "-document_date"})
                self.assertEqual([m.pk for m in list_resp.context["page_obj"]], [dated.pk, pub_no_meta.pk])
                filtered_resp = self.client.get(reverse("home"), {"q": "x", "document_after": "2019-01-01"})
                self.assertEqual([m.pk for m in filtered_resp.context["page_obj"]], [dated.pk])

    def test_settings_static_root_env_override(self):
        with tempfile.TemporaryDirectory() as directory:
            custom_static = str(Path(directory) / "custom_static")
            env = {
                **os.environ,
                "STATIC_ROOT": custom_static,
                "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": "test-secret-key-" + ("x" * 50),
                "DJANGO_SETTINGS_MODULE": "config.settings",
            }
            proc = subprocess.run(
                [sys.executable, "-c", "from django.conf import settings; print(settings.STATIC_ROOT)"],
                cwd=settings.BASE_DIR,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc.stdout.strip(), custom_static)

    def test_parse_ascii_int_enforces_64bit_and_length_bounds(self):
        from ..services.bibliography import parse_bibtex

        self.assertEqual(parse_ascii_int("9223372036854775807"), MAX_DB_INT64)
        self.assertEqual(parse_ascii_int(" 42 "), 42)
        self.assertIsNone(parse_ascii_int("9223372036854775808"))
        self.assertIsNone(parse_ascii_int("9" * 30))
        self.assertIsNone(parse_ascii_int("9" * 5000))
        self.assertIsNone(parse_ascii_int("0" * 20 + "1"))
        self.assertIsNone(parse_ascii_int(10**5000))
        self.assertIsNone(parse_ascii_int(True))
        self.assertEqual(parse_ascii_int("32767", max_value=32767), 32767)
        self.assertIsNone(parse_ascii_int("32768", max_value=32767))

        # Direct search_materials DB fallback and parse_bibtex must handle huge digit inputs
        self.assertEqual(list(search_materials(self.alice, "9" * 5000)), [])
        parsed = parse_bibtex(
            f"@article{{k, title={{T}}, date={{{'9' * 5000}-{'9' * 5000}-01}}, month={{{'9' * 5000}}}, day={{{'9' * 30}}}}}"
        )
        self.assertIsNone(parsed["publication_year"])
        self.assertIsNone(parsed["publication_month"])
        self.assertIsNone(parsed["publication_date"])

    def test_oversized_and_huge_ascii_ints_never_return_500(self):
        import uuid

        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        UserAccountState.objects.filter(user=self.admin).update(must_change_password=False)
        active_folder = create_folder(self.group, None, "ActiveDir", self.admin)
        deleted_folder = create_folder(self.group, None, "DelDir", self.admin)
        deleted_folder.deleted_at = timezone.now()
        deleted_folder.deletion_batch = uuid.uuid4()
        deleted_folder.save(update_fields=["deleted_at", "deletion_batch"])
        admin_material = Material.objects.create(
            title="Admin Boundary Material", uploaded_by=self.admin, folder=active_folder
        )
        admin_material.groups.add(self.group)
        alice_material = Material.objects.create(
            title="Alice Boundary Material", uploaded_by=self.alice, folder=active_folder
        )
        alice_material.groups.add(self.group)

        for value in ("9" * 30, "9" * 5000):
            for user, owned_material in ((self.alice, alice_material), (self.admin, admin_material)):
                self.client.force_login(user)
                for param in ("category", "uploader", "group", "folder", "collection", "year", "q"):
                    resp = self.client.get(reverse("home"), {param: value})
                    self.assertEqual(resp.status_code, 200, f"home ?{param}=len({len(value)}) failed")

                pub_resp = self.client.get(reverse("publications"), {"year": value, "group": value})
                self.assertEqual(pub_resp.status_code, 200)

                upload_resp = self.client.get(reverse("upload"), {"folder": value})
                self.assertEqual(upload_resp.status_code, 404)

                bulk_resp = self.client.post(reverse("bulk_materials"), {"materials": [value]})
                self.assertEqual(bulk_resp.status_code, 302)

                bulk_target_resp = self.client.post(
                    reverse("bulk_materials"),
                    {"materials": [owned_material.pk], "action": "category", "target": value},
                )
                self.assertEqual(bulk_target_resp.status_code, 200)

                batch_resp = self.client.post(reverse("batch_folders"), {"folders": [value]})
                self.assertEqual(batch_resp.status_code, 302)

                move_mat_resp = self.client.post(
                    reverse("move_materials"),
                    {"materials": [owned_material.pk], "folder": value, "confirmed": "yes"},
                )
                self.assertEqual(move_mat_resp.status_code, 404)

            self.client.force_login(self.admin)
            restore_resp = self.client.post(
                reverse("folder_restore", args=[deleted_folder.pk]),
                {"name": "DelDir", "parent": value},
            )
            self.assertEqual(restore_resp.status_code, 404)

            folder_move_resp = self.client.post(
                reverse("folder_move", args=[self.group.pk, active_folder.pk]),
                {"name": "ActiveDir", "parent": value},
            )
            self.assertEqual(folder_move_resp.status_code, 404)

            batch_move_resp = self.client.post(
                reverse("batch_folders"),
                {"folders": [active_folder.pk], "operation": "move", "parent": value, "confirmed": "yes"},
            )
            self.assertEqual(batch_move_resp.status_code, 200)

    def test_year_range_and_f04_parity_between_home_and_publications(self):
        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        UserAccountState.objects.filter(user=self.admin).update(must_change_password=False)
        pub_2024 = Material.objects.create(
            title="2024 成果",
            uploaded_by=self.alice,
            record_type=Material.RecordType.PUBLICATION,
        )
        pub_2024.groups.add(self.group)
        PublicationMetadata.objects.create(material=pub_2024, publication_year=2024)

        pub_2023 = Material.objects.create(
            title="2023 成果",
            uploaded_by=self.alice,
            record_type=Material.RecordType.PUBLICATION,
        )
        pub_2023.groups.add(self.group)
        PublicationMetadata.objects.create(material=pub_2023, publication_date=date(2023, 5, 1))

        self.client.force_login(self.alice)
        for year_val in ("2024", "0", "0000", "0" * 50, "10000", "20245", "32767", "32768", "99999", "9" * 30, "-2024"):
            home_resp = self.client.get(reverse("home"), {"year": year_val, "record_type": "publication"})
            pubs_resp = self.client.get(reverse("publications"), {"year": year_val})
            self.assertEqual(home_resp.status_code, 200, msg=f"home year={year_val!r}")
            self.assertEqual(pubs_resp.status_code, 200, msg=f"publications year={year_val!r}")
            home_ids = sorted(m.pk for m in home_resp.context["page_obj"])
            pubs_ids = sorted(m.pk for m in pubs_resp.context["page_obj"])
            self.assertEqual(home_ids, pubs_ids, msg=f"F-04 parity mismatch for year={year_val!r}")
            if year_val == "2024":
                self.assertEqual(home_ids, [pub_2024.pk])
            else:
                self.assertEqual(home_ids, sorted([pub_2023.pk, pub_2024.pk]))

    def test_home_invalid_date_filters_and_parse_safe_date(self):
        self.assertIsNone(parse_safe_date(None))
        self.assertIsNone(parse_safe_date(123))
        self.assertIsNone(parse_safe_date("2024-02-30"))
        self.assertIsNone(parse_safe_date("0000-01-01"))
        self.assertIsNone(parse_safe_date("2024-99-99"))
        self.assertEqual(parse_safe_date(" 2024-02-29 "), date(2024, 2, 29))

        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        self.client.force_login(self.alice)
        for param in ("after", "before", "document_after", "document_before"):
            for bad_date in ("2024-02-30", "0000-01-01", "0000-00-00", "2024-13-01", "9999-99-99"):
                resp = self.client.get(reverse("home"), {param: bad_date})
                self.assertEqual(resp.status_code, 200, msg=f"{param}={bad_date}")

    def test_model_choice_and_multiple_choice_fields_reject_oversized_int_without_overflow(self):
        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        UserAccountState.objects.filter(user=self.admin).update(must_change_password=False)
        mat = Material.objects.create(title="表单溢出测试", uploaded_by=self.alice)
        mat.groups.add(self.group)

        for bad_pk in ("9" * 30, "9223372036854775808", "0", "-1"):
            self.client.force_login(self.alice)
            up_resp = self.client.post(
                reverse("upload"),
                {
                    "record_type": "material",
                    "title": "T",
                    "groups": [bad_pk],
                    "collections": [bad_pk],
                    "category": bad_pk,
                    "journal": bad_pk,
                    "files": SimpleUploadedFile("t.txt", b"x"),
                },
            )
            self.assertEqual(up_resp.status_code, 200)
            self.assertIn("groups", up_resp.context["form"].errors)
            self.assertIn("collections", up_resp.context["form"].errors)
            self.assertIn("category", up_resp.context["form"].errors)
            self.assertIn("journal", up_resp.context["form"].errors)

            edit_resp = self.client.post(
                reverse("edit_material", args=[mat.pk]),
                {
                    "record_type": "material",
                    "title": "T",
                    "groups": [bad_pk],
                    "collections": [bad_pk],
                    "category": bad_pk,
                    "journal": bad_pk,
                },
            )
            self.assertEqual(edit_resp.status_code, 200)
            self.assertIn("groups", edit_resp.context["form"].errors)

            self.client.force_login(self.admin)
            coll_resp = self.client.post(
                reverse("manage_collections"),
                {"name": "C", "groups": [bad_pk]},
            )
            self.assertEqual(coll_resp.status_code, 200)
            self.assertIn("groups", coll_resp.context["form"].errors)

            user_create_resp = self.client.post(
                reverse("manage_users"),
                {"username": "new-overflow-user", "archive_groups": [bad_pk]},
            )
            self.assertEqual(user_create_resp.status_code, 200)
            self.assertIn("archive_groups", user_create_resp.context["form"].errors)

            user_edit_resp = self.client.post(
                reverse("edit_managed_user", args=[self.alice.pk]),
                {"username": self.alice.username, "is_active": "on", "archive_groups": [bad_pk]},
            )
            self.assertEqual(user_edit_resp.status_code, 200)
            self.assertIn("archive_groups", user_edit_resp.context["form"].errors)

            group_resp = self.client.post(
                reverse("manage_groups"),
                {"name": "OverflowGroup", "members": [bad_pk], "managers": [bad_pk], "is_active": "on"},
            )
            self.assertEqual(group_resp.status_code, 200)
            self.assertIn("members", group_resp.context["form"].errors)
            self.assertIn("managers", group_resp.context["form"].errors)

    def test_parse_bibtex_rejects_negative_unicode_and_invalid_calendar_dates(self):
        from ..services.bibliography import parse_bibtex

        self.assertIsNone(parse_ascii_int("0", min_value=1))
        self.assertEqual(parse_ascii_int("1", min_value=1, max_value=9999), 1)
        self.assertEqual(parse_ascii_int("9999", min_value=1, max_value=9999), 9999)
        self.assertIsNone(parse_ascii_int("10000", min_value=1, max_value=9999))

        for bib, expected_year, expected_month in (
            ("@article{k, title={T}, date={0000-00-00}}", None, None),
            ("@article{k, title={T}, date={2024-02-31}}", 2024, 2),
            ("@article{k, title={T}, year={-1}, month={\u0663}}", None, None),
            ("@article{k, title={T}, year={\u0663}, month={-1}}", None, None),
            ("@article{k, title={T}, year={0000}, month={13}}", None, None),
            ("@article{k, title={T}, year={99999}}", None, None),
            ("@article{k, title={T}, year={10000}}", None, None),
            ("@article{k, title={T}, year={20245}}", None, None),
        ):
            parsed = parse_bibtex(bib)
            self.assertIsNone(parsed["publication_date"], msg=bib)
            self.assertEqual(parsed["publication_year"], expected_year, msg=bib)
            self.assertEqual(parsed["publication_month"], expected_month, msg=bib)

        valid_bib = parse_bibtex("@article{k, title={T}, year={2024}}")
        self.assertEqual(valid_bib["publication_year"], 2024)
        fallback_bib = parse_bibtex("@article{k, title={T}, year={99999}, date={2024-05-12}}")
        self.assertEqual(fallback_bib["publication_year"], 2024)
        self.assertEqual(fallback_bib["publication_date"], date(2024, 5, 12))

    def test_autofield_user_pk_enforces_int32_bounds_in_forms_and_home_uploader(self):
        from ..forms import ArchiveGroupForm, BoundedModelChoiceField, BoundedModelMultipleChoiceField

        UserAccountState.objects.filter(user=self.alice).update(must_change_password=False)
        UserAccountState.objects.filter(user=self.admin).update(must_change_password=False)
        users = get_user_model()
        user_max32 = users.objects.create_user(pk=MAX_DB_INT32, username="max32-user", password="Safe-password-!2026")
        choice_field = BoundedModelChoiceField(queryset=users.objects.all())
        multi_field = BoundedModelMultipleChoiceField(queryset=users.objects.all())

        for out_of_range_pk in (str(MAX_DB_INT32 + 1), str(MAX_DB_INT64)):
            with self.assertNumQueries(0):
                with self.assertRaises(forms.ValidationError):
                    choice_field.clean(out_of_range_pk)
            with self.assertNumQueries(0):
                with self.assertRaises(forms.ValidationError):
                    multi_field.clean([out_of_range_pk])

            group_form = ArchiveGroupForm(
                data={
                    "name": "Int32BoundGroup",
                    "members": [out_of_range_pk],
                    "managers": [out_of_range_pk],
                    "is_active": "on",
                }
            )
            self.assertFalse(group_form.is_valid())
            self.assertIn("members", group_form.errors)
            self.assertIn("managers", group_form.errors)

            self.client.force_login(self.admin)
            group_resp = self.client.post(
                reverse("manage_groups"),
                {
                    "name": "Int32BoundGroup",
                    "members": [out_of_range_pk],
                    "managers": [out_of_range_pk],
                    "is_active": "on",
                },
            )
            self.assertEqual(group_resp.status_code, 200)
            self.assertIn("members", group_resp.context["form"].errors)
            self.assertIn("managers", group_resp.context["form"].errors)

        self.assertEqual(choice_field.clean(str(MAX_DB_INT32)), user_max32)
        self.assertEqual(choice_field.clean(user_max32), user_max32)
        self.assertEqual(list(multi_field.clean([str(MAX_DB_INT32)])), [user_max32])
        self.assertCountEqual(list(multi_field.clean([self.alice, user_max32])), [self.alice, user_max32])
        with self.assertRaises(forms.ValidationError):
            multi_field.clean([users(username="unsaved")])

        valid_group_form = ArchiveGroupForm(
            data={
                "name": "MaxInt32ValidGroup",
                "members": [str(MAX_DB_INT32)],
                "managers": [str(MAX_DB_INT32)],
                "is_active": "on",
            }
        )
        self.assertTrue(valid_group_form.is_valid(), valid_group_form.errors)

        mat = Material.objects.create(title="Int32 Uploader Filter Material", uploaded_by=self.alice)
        mat.groups.add(self.group)
        self.client.force_login(self.alice)
        for out_of_range_pk in (str(MAX_DB_INT32 + 1), str(MAX_DB_INT64)):
            with CaptureQueriesContext(connection) as queries:
                resp = self.client.get(reverse("home"), {"uploader": out_of_range_pk})
            self.assertEqual(resp.status_code, 200)
            self.assertIn(mat, list(resp.context["page_obj"]))
            self.assertFalse(
                any(out_of_range_pk in q["sql"] for q in queries),
                msg=f"Out-of-range uploader PK {out_of_range_pk} leaked into SQL query",
            )

    def test_bounded_model_choice_fields_reject_wrong_model_and_non_int_str_with_zero_queries(self):
        from ..forms import BoundedModelChoiceField, BoundedModelMultipleChoiceField

        users = get_user_model()
        choice_field = BoundedModelChoiceField(queryset=users.objects.all())
        multi_field = BoundedModelMultipleChoiceField(queryset=users.objects.all())
        wrong_group = ArchiveGroup.objects.create(pk=99, name=str(self.alice.pk))
        wrong_group_null = ArchiveGroup(pk=100, name=f"{self.alice.pk}\x00")
        unsaved_user = users(username="unsaved-bounded-check")

        for bad_single in (wrong_group, wrong_group_null, True, False, 1.0, object(), unsaved_user):
            with self.assertNumQueries(0):
                with self.assertRaises(forms.ValidationError) as ctx:
                    choice_field.to_python(bad_single)
                self.assertEqual(ctx.exception.code, "invalid_choice")

        for empty_val in (None, ""):
            with self.assertNumQueries(0):
                self.assertIsNone(choice_field.to_python(empty_val))

        with self.assertNumQueries(0):
            with self.assertRaises(forms.ValidationError) as ctx:
                choice_field.to_python(f"{self.alice.pk}\x00")
            self.assertEqual(ctx.exception.code, "null_characters_not_allowed")

        self.assertEqual(choice_field.to_python(self.alice), self.alice)

        for bad_multi in (wrong_group, wrong_group_null, True, False, 1.0, object(), None):
            with self.assertNumQueries(0):
                with self.assertRaises(forms.ValidationError) as ctx:
                    multi_field._check_values([bad_multi])
                self.assertEqual(ctx.exception.code, "invalid_pk_value")

        with self.assertNumQueries(0):
            with self.assertRaises(forms.ValidationError) as ctx:
                multi_field._check_values([unsaved_user])
            self.assertEqual(ctx.exception.code, "invalid_list")

        with self.assertNumQueries(0):
            with self.assertRaises(forms.ValidationError) as ctx:
                multi_field._check_values([f"{self.alice.pk}\x00"])
            self.assertEqual(ctx.exception.code, "null_characters_not_allowed")

        self.assertEqual(list(multi_field._check_values([self.alice])), [self.alice])

        self.assertIsNone(parse_ascii_int(wrong_group))
        self.assertIsNone(parse_ascii_int(1.0))
        self.assertIsNone(parse_ascii_int(True))
        self.assertIsNone(parse_ascii_int(False))
        self.assertIsNone(parse_ascii_int(object()))
