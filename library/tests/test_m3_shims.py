from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rq.utils import import_attribute

import library.search as search_shim
import library.services.search as search_service
import library.services.tasks as tasks_service
import library.tasks as tasks_shim
import library.views as views_shim

from ..models import ArchiveGroup, Folder, Material, MaterialVersion, UserAccountState


class M3ShimCompatibilityTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="shim_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = user_model.objects.create_user(
            username="shim_member",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="垫片测试项目")
        self.group.members.add(self.member, self.staff)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="测试目录", created_by=self.staff)
        self.other_folder = Folder.objects.create(group=self.group, name="目标目录", created_by=self.staff)

    def _create_material(self, *, title="垫片资料", extension=".txt", content=b"hello", folder=None):
        material = Material.objects.create(
            title=title,
            uploaded_by=self.member,
            folder=folder or self.folder,
        )
        material.groups.add(self.group)
        version = MaterialVersion.objects.create(
            material=material,
            version_number=1,
            original_file=SimpleUploadedFile(f"sample{extension}", content),
            original_name=f"sample{extension}",
            extension=extension,
            file_size=len(content),
            status=MaterialVersion.Status.READY,
            created_by=self.member,
        )
        material.current_version = version
        material.save(update_fields=["current_version"])
        return material, version

    def test_tasks_shim_exports_and_rq_dotted_paths(self):
        self.assertIn("index_versions", tasks_shim.__all__)
        self.assertTrue(hasattr(tasks_shim, "index_versions"))
        self.assertIs(import_attribute("library.tasks.process_version"), tasks_shim.process_version)
        self.assertIs(import_attribute("library.tasks.index_versions_task"), tasks_shim.index_versions_task)

    def test_index_versions_task_interception_across_shim_and_service_targets(self):
        for target in (
            "library.tasks.index_versions",
            "library.search.index_versions",
            "library.services.tasks.index_versions",
            "library.services.search.index_versions",
        ):
            with self.subTest(target=target), patch(target) as mocked:
                tasks_shim.index_versions_task([101, 102])
                mocked.assert_called_once_with([101, 102])

    def test_process_version_is_docx_and_index_version_interception(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            _, version = self._create_material(title="DOCX 垫片", extension=".docx", content=b"not-a-zip")
            for target in ("library.tasks._is_docx", "library.services.tasks._is_docx"):
                with (
                    self.subTest(is_docx_target=target),
                    patch(target, return_value=False) as docx_mock,
                    patch("library.tasks.index_version") as index_mock,
                ):
                    status = tasks_shim.process_version(version.pk)
                    self.assertEqual(status, MaterialVersion.Status.FAILED)
                    docx_mock.assert_called_once()
                    index_mock.assert_called_once()

            for target in (
                "library.tasks.index_version",
                "library.search.index_version",
                "library.services.tasks.index_version",
                "library.services.search.index_version",
            ):
                with self.subTest(index_target=target), patch(target) as index_mock:
                    _, txt_ver = self._create_material(title="TXT 垫片", extension=".txt", content=b"abc")
                    status = tasks_shim.process_version(txt_ver.pk)
                    self.assertEqual(status, MaterialVersion.Status.READY)
                    index_mock.assert_called_once()

    def test_search_headers_and_enqueue_index_versions_interception(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            _, version = self._create_material()
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"hits": []}
            for target in ("library.search._headers", "library.services.search._headers"):
                with (
                    self.subTest(headers_target=target),
                    override_settings(MEILI_ENABLED=True),
                    patch(target, return_value={"X-Test": "1"}) as headers_mock,
                    patch("library.search.ensure_index"),
                    patch("library.search.requests.put", return_value=mock_resp) as put_mock,
                    patch("library.search.requests.post", return_value=mock_resp) as post_mock,
                ):
                    search_shim.index_version(version)
                    search_shim.search_materials(self.member, "垫片")
                    self.assertEqual(headers_mock.call_count, 2)
                    self.assertEqual(put_mock.call_args.kwargs["headers"], {"X-Test": "1"})
                    self.assertEqual(post_mock.call_args.kwargs["headers"], {"X-Test": "1"})

            for target in ("library.search.index_versions", "library.services.search.index_versions"):
                with (
                    self.subTest(mode="sync", target=target),
                    override_settings(MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=True),
                    patch(target) as idx_mock,
                ):
                    search_shim.enqueue_index_versions([version.pk])
                    idx_mock.assert_called_once_with([version.pk])

                with (
                    self.subTest(mode="rq_fallback", target=target),
                    override_settings(MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=False),
                    patch("django_rq.get_queue", side_effect=RuntimeError("redis down")),
                    patch("django_rq.enqueue", side_effect=RuntimeError("redis down")),
                    patch(target) as idx_mock,
                ):
                    search_shim.enqueue_index_versions([version.pk])
                    idx_mock.assert_called_once_with([version.pk])

    def test_enqueue_processing_helper_interception(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            _, version = self._create_material()
            for target in ("library.tasks.process_version", "library.services.tasks.process_version"):
                with (
                    self.subTest(sync_target=target),
                    override_settings(DEV_SYNC_FILE_PROCESSING=True),
                    patch(target) as proc_mock,
                ):
                    views_shim._enqueue_processing(version.pk)
                    proc_mock.assert_called_once_with(version.pk)

            for target in (
                "library.search.index_version",
                "library.services.search.index_version",
                "library.tasks.index_version",
                "library.services.tasks.index_version",
            ):
                with (
                    self.subTest(fallback_target=target),
                    override_settings(DEV_SYNC_FILE_PROCESSING=False),
                    patch("django_rq.enqueue", side_effect=RuntimeError("redis down")),
                    patch(target) as index_mock,
                ):
                    views_shim._enqueue_processing(version.pk)
                    index_mock.assert_called_once()
                    self.assertEqual(index_mock.call_args.args[0].pk, version.pk)

    def test_views_enqueue_index_versions_interception(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            for target in (
                "library.views.enqueue_index_versions",
                "library.search.enqueue_index_versions",
                "library.services.search.enqueue_index_versions",
            ):
                mat, ver = self._create_material(title=f"删除-{target}")
                with (
                    self.subTest(view="delete_material", target=target),
                    patch(target) as enq_mock,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    resp = self.client.post(reverse("delete_material", args=[mat.pk]))
                    self.assertEqual(resp.status_code, 302)
                enq_mock.assert_called_once_with([ver.pk])

            mat, ver = self._create_material(title="移动与批量")
            with (
                patch("library.views.enqueue_index_versions") as enq_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self.client.post(
                    reverse("move_materials"),
                    {"materials": [mat.pk], "folder": self.other_folder.pk, "confirmed": "yes"},
                )
                self.assertEqual(resp.status_code, 302)
            enq_mock.assert_called_once_with([ver.pk])

            with (
                patch("library.search.enqueue_index_versions") as enq_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self.client.post(
                    reverse("bulk_materials"),
                    {"materials": [mat.pk], "action": "delete", "confirmed": "yes"},
                )
                self.assertEqual(resp.status_code, 302)
            enq_mock.assert_called_once_with([ver.pk])

            with (
                patch("library.services.search.enqueue_index_versions") as enq_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self.client.post(reverse("restore_material", args=[mat.pk]))
                self.assertEqual(resp.status_code, 302)
            enq_mock.assert_called_once_with([ver.pk])

            sub_folder = Folder.objects.create(group=self.group, name="批量目录", created_by=self.staff)
            sub_mat, sub_ver = self._create_material(title="目录删除资料", folder=sub_folder)
            with (
                patch("library.views.enqueue_index_versions") as enq_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self.client.post(
                    reverse("folder_delete", args=[self.group.pk, sub_folder.pk]),
                    {"confirmed": "yes"},
                )
                self.assertEqual(resp.status_code, 302)
            enq_mock.assert_called_once_with([sub_ver.pk])

            with (
                patch("library.search.enqueue_index_versions") as enq_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self.client.post(reverse("folder_restore", args=[sub_folder.pk]), {"name": sub_folder.name})
                self.assertEqual(resp.status_code, 302)
            enq_mock.assert_called_once_with([sub_ver.pk])

            with (
                patch("library.views.enqueue_index_versions") as enq_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self.client.post(
                    reverse("batch_folders"),
                    {"folders": [sub_folder.pk], "operation": "delete", "confirmed": "yes"},
                )
                self.assertEqual(resp.status_code, 302)
            enq_mock.assert_called_once_with([sub_ver.pk])

    def test_views_search_materials_interception(self):
        self.client.force_login(self.member)
        for target in (
            "library.views.search_materials",
            "library.search.search_materials",
            "library.services.search.search_materials",
        ):
            with self.subTest(target=target), patch(target, return_value=[]) as search_mock:
                home_resp = self.client.get(reverse("home"), {"q": "测试"})
                browse_resp = self.client.get(reverse("folder_root", args=[self.group.pk]), {"q": "测试"})
                self.assertEqual(home_resp.status_code, 200)
                self.assertEqual(browse_resp.status_code, 200)
                self.assertEqual(search_mock.call_count, 2)

    def test_views_all_runtime_shim_exports_intercept(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            with patch("library.views._get_client_ip", return_value="10.1.2.3") as ip_mock:
                resp = self.client.post(
                    reverse("login"),
                    {"username": self.member.username, "password": "test-password-!2026"},
                )
                self.assertEqual(resp.status_code, 302)
                ip_mock.assert_called_once()

            self.client.force_login(self.staff)
            mat, ver = self._create_material(extension=".pdf", content=b"%PDF-1.4\nbody")

            with patch(
                "library.views._group_queryset", return_value=ArchiveGroup.objects.filter(pk=self.group.pk)
            ) as gq:
                self.assertEqual(self.client.get(reverse("home")).status_code, 200)
                gq.assert_called_once()

            with patch("library.views._audit") as audit_mock:
                self.assertEqual(self.client.get(reverse("download_material", args=[mat.pk])).status_code, 200)
                audit_mock.assert_called_once()

            with patch("library.views.audit") as pub_audit_mock:
                resp = self.client.post(
                    reverse("root_folder_create", args=[self.group.pk]),
                    {"name": "审计新建目录", "description": ""},
                )
                self.assertEqual(resp.status_code, 302)
                pub_audit_mock.assert_called_once()

            with patch("library.views._can_retry_version", return_value=False) as retry_mock:
                self.assertEqual(self.client.get(reverse("material_detail", args=[mat.pk])).status_code, 200)
                retry_mock.assert_called_once()

            with patch(
                "library.views._preview_asset",
                return_value=(ver.original_file, "sample.pdf", "application/pdf"),
            ) as preview_mock:
                self.assertEqual(self.client.get(reverse("preview_material", args=[mat.pk])).status_code, 200)
                preview_mock.assert_called_once()

            with patch("library.views._save_publication") as save_pub_mock:
                resp = self.client.post(
                    reverse("edit_material", args=[mat.pk]),
                    {
                        "title": "成果测试",
                        "description": "",
                        "tags": "",
                        "groups": [self.group.pk],
                        "record_type": Material.RecordType.PUBLICATION,
                        "journal_name": "Test Journal",
                        "publication_year": "2025",
                    },
                )
                self.assertEqual(resp.status_code, 302)
                save_pub_mock.assert_called_once()

            with patch("library.views.selected_materials", return_value=[mat]) as sel_mock:
                self.assertEqual(
                    self.client.post(reverse("bulk_materials"), {"materials": [mat.pk]}).status_code,
                    200,
                )
                sel_mock.assert_called_once()

            with patch(
                "library.views.subtree_records", return_value=({self.folder.pk}, Material.objects.none())
            ) as sub:
                self.assertEqual(
                    self.client.get(reverse("folder_delete", args=[self.group.pk, self.folder.pk])).status_code,
                    200,
                )
                sub.assert_called_once()

            with (
                patch("library.views._enqueue_processing") as proc_mock,
                self.captureOnCommitCallbacks(execute=True),
            ):
                resp = self.client.post(
                    reverse("replace_material", args=[mat.pk]),
                    {"file": SimpleUploadedFile("v2.pdf", b"%PDF-1.4\nv2")},
                )
                self.assertEqual(resp.status_code, 302)
            proc_mock.assert_called_once()

    def test_shim_and_service_symbol_identities_remain_consistent(self):
        self.assertIs(search_shim._headers, search_service._headers)
        self.assertIs(search_shim.index_versions, search_service.index_versions)
        self.assertIs(tasks_shim.index_versions, tasks_service.index_versions)
        self.assertIs(tasks_shim._is_docx, tasks_service._is_docx)
