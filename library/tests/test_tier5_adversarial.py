from datetime import date, timedelta
import io
from pathlib import Path
import struct
import tempfile
from unittest.mock import MagicMock, patch
import zipfile
import zlib

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image
import requests

from ..forms import JournalForm, ManagedUserEditForm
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
    StoredFile,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from ..search import (
    _headers,
    _wait_for_task,
    ensure_index,
    index_version,
    index_versions,
    search_materials,
    update_index_settings,
)
from ..services.tasks import _is_docx, process_version
from ..services.uploads import create_version
from ..views._helpers import _enqueue_processing


def _make_png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    chunk = chunk_type + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)


class Tier5AdversarialBackendTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.superuser = users.objects.create_superuser("t5-super", password="Safe-password-!2026")
        cls.staff = users.objects.create_user("t5-staff", password="Safe-password-!2026", is_staff=True)
        cls.alice = users.objects.create_user("t5-alice", password="Safe-password-!2026")
        cls.bob = users.objects.create_user("t5-bob", password="Safe-password-!2026")
        cls.nogroup = users.objects.create_user("t5-nogroup", password="Safe-password-!2026")
        for user in (cls.superuser, cls.staff, cls.alice, cls.bob, cls.nogroup):
            UserAccountState.objects.create(user=user, must_change_password=False)
        cls.g1 = ArchiveGroup.objects.create(name="T5组一")
        cls.g2 = ArchiveGroup.objects.create(name="T5组二")
        cls.g1.members.add(cls.alice, cls.staff)
        cls.g2.members.add(cls.bob, cls.staff)
        cls.f1 = Folder.objects.create(group=cls.g1, name="根目录1", created_by=cls.alice)
        cls.f2 = Folder.objects.create(group=cls.g2, name="根目录2", created_by=cls.bob)

    def test_system_status_pending_count_excludes_soft_deleted_material_and_folder(self):
        # BUG-T5-02 regression + /system/ Meili & Redis/RQ fallback checks
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            del_folder = Folder.objects.create(
                group=self.g1, name="已删待处理目录", created_by=self.alice, deleted_at=timezone.now()
            )
            m_del = Material.objects.create(
                title="软删待处理", uploaded_by=self.alice, folder=self.f1, deleted_at=timezone.now()
            )
            m_del.groups.add(self.g1)
            v1 = create_version(
                material=m_del, uploaded_file=SimpleUploadedFile("a.txt", b"a"), user=self.alice, version_number=1
            )
            v1.status = MaterialVersion.Status.PENDING
            v1.save(update_fields=["status"])

            m_fdel = Material.objects.create(title="已删目录处理中", uploaded_by=self.alice, folder=del_folder)
            m_fdel.groups.add(self.g1)
            v2 = create_version(
                material=m_fdel, uploaded_file=SimpleUploadedFile("b.txt", b"b"), user=self.alice, version_number=1
            )
            v2.status = MaterialVersion.Status.PROCESSING
            v2.save(update_fields=["status"])

            m_active = Material.objects.create(title="活跃待处理", uploaded_by=self.alice, folder=self.f1)
            m_active.groups.add(self.g1)
            v3 = create_version(
                material=m_active, uploaded_file=SimpleUploadedFile("c.txt", b"c"), user=self.alice, version_number=1
            )
            v3.status = MaterialVersion.Status.PENDING
            v3.save(update_fields=["status"])

            self.client.force_login(self.staff)
            ok_resp = MagicMock(ok=True)
            with (
                override_settings(
                    MEILI_ENABLED=True,
                    DEV_SYNC_FILE_PROCESSING=False,
                    RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:0/0"}},
                ),
                patch("library.views.system.requests.get", return_value=ok_resp),
            ):
                resp = self.client.get(reverse("system_status"))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.context["pending_count"], 1)
            self.assertTrue(resp.context["search_available"])
            self.assertFalse(resp.context["redis_available"])

    def test_png_and_pdf_preview_valid_truncated_bad_signature_and_decompression_bomb(self):
        # BUG-T5-01 regression + files.py PNG/PDF coverage
        buf = io.BytesIO()
        Image.new("RGB", (2, 2), color=(10, 20, 30)).save(buf, format="PNG")
        valid_png = buf.getvalue()
        bomb_png = (
            b"\x89PNG\r\n\x1a\n"
            + _make_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 100000, 100000, 8, 2, 0, 0, 0))
            + _make_png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
            + _make_png_chunk(b"IEND", b"")
        )
        truncated_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRbroken"
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            m_ok = Material.objects.create(title="正常PNG", uploaded_by=self.alice, folder=self.f1)
            m_ok.groups.add(self.g1)
            v_ok = create_version(
                material=m_ok, uploaded_file=SimpleUploadedFile("ok.png", valid_png), user=self.alice, version_number=1
            )
            m_ok.current_version = v_ok
            m_ok.save()

            m_bomb = Material.objects.create(title="炸弹PNG", uploaded_by=self.alice, folder=self.f1)
            m_bomb.groups.add(self.g1)
            v_bomb = create_version(
                material=m_bomb,
                uploaded_file=SimpleUploadedFile("bomb.png", bomb_png),
                user=self.alice,
                version_number=1,
            )
            m_bomb.current_version = v_bomb
            m_bomb.save()

            m_trunc = Material.objects.create(title="截断PNG", uploaded_by=self.alice, folder=self.f1)
            m_trunc.groups.add(self.g1)
            v_trunc = create_version(
                material=m_trunc,
                uploaded_file=SimpleUploadedFile("trunc.png", truncated_png),
                user=self.alice,
                version_number=1,
            )
            m_trunc.current_version = v_trunc
            m_trunc.save()

            m_bad_pdf = Material.objects.create(title="伪造PDF", uploaded_by=self.alice, folder=self.f1)
            m_bad_pdf.groups.add(self.g1)
            v_bad_pdf = create_version(
                material=m_bad_pdf,
                uploaded_file=SimpleUploadedFile("bad.pdf", b"NOT-A-PDF"),
                user=self.alice,
                version_number=1,
            )
            m_bad_pdf.current_version = v_bad_pdf
            m_bad_pdf.save()

            client = Client(raise_request_exception=False)
            client.force_login(self.alice)
            ok_prev = client.get(reverse("version_preview", args=[m_ok.pk, v_ok.pk]))
            self.assertEqual(ok_prev.status_code, 200)
            ok_cont = client.get(reverse("version_preview_content", args=[m_ok.pk, v_ok.pk]))
            self.assertEqual(ok_cont.status_code, 200)
            self.assertEqual(ok_cont.headers["Content-Type"], "image/png")
            self.assertIn("no-store", ok_cont.headers["Cache-Control"])
            ok_cont.close()

            for bad_mat in (m_bomb, m_trunc, m_bad_pdf):
                prev = client.get(reverse("preview_material", args=[bad_mat.pk]))
                self.assertRedirects(prev, reverse("material_detail", args=[bad_mat.pk]), fetch_redirect_response=False)
                cont = client.get(reverse("preview_content", args=[bad_mat.pk]))
                self.assertEqual(cont.status_code, 404)

    def test_managed_user_edit_form_rejects_case_insensitive_duplicate_username(self):
        # BUG-T5-03 regression
        bad_form = ManagedUserEditForm(
            data={
                "username": self.alice.username.upper(),
                "first_name": "",
                "last_name": "",
                "email": "",
                "is_active": "on",
            },
            instance=self.bob,
            group_queryset=ArchiveGroup.objects.none(),
            actor=self.superuser,
        )
        self.assertFalse(bad_form.is_valid())
        self.assertIn("username", bad_form.errors)

        same_user_form = ManagedUserEditForm(
            data={
                "username": self.alice.username.upper(),
                "first_name": "",
                "last_name": "",
                "email": "",
                "is_active": "on",
            },
            instance=self.alice,
            group_queryset=ArchiveGroup.objects.none(),
            actor=self.superuser,
        )
        self.assertTrue(same_user_form.is_valid(), same_user_form.errors)

    def test_restore_material_in_deleted_folder_redirects_non_staff_to_home(self):
        # BUG-T5-04 regression (materials.py:377)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            del_folder = Folder.objects.create(
                group=self.g1, name="已删目录", created_by=self.alice, deleted_at=timezone.now()
            )
            mat = Material.objects.create(
                title="目录已删资料",
                uploaded_by=self.alice,
                folder=del_folder,
                deleted_at=timezone.now(),
            )
            mat.groups.add(self.g1)

            self.client.force_login(self.alice)
            non_staff_resp = self.client.post(reverse("restore_material", args=[mat.pk]))
            self.assertRedirects(non_staff_resp, reverse("home"), fetch_redirect_response=False)

            self.client.force_login(self.staff)
            staff_resp = self.client.post(reverse("restore_material", args=[mat.pk]))
            self.assertRedirects(staff_resp, reverse("recycle_bin"), fetch_redirect_response=False)

    def test_search_sort_document_date_ascending_tie_break_matches_orm_and_meili_list(self):
        # BUG-T5-04 regression (search.py:216)
        now = timezone.now()
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            m_older = Material.objects.create(
                title="TieDoc Older",
                uploaded_by=self.alice,
                folder=self.f1,
                document_date=date(2024, 6, 15),
            )
            m_newer = Material.objects.create(
                title="TieDoc Newer",
                uploaded_by=self.alice,
                folder=self.f1,
                document_date=date(2024, 6, 15),
            )
            m_earlier_date = Material.objects.create(
                title="TieDoc EarlierDate",
                uploaded_by=self.alice,
                folder=self.f1,
                document_date=date(2024, 1, 10),
            )
            for mat in (m_older, m_newer, m_earlier_date):
                mat.groups.add(self.g1)
            Material.objects.filter(pk=m_older.pk).update(created_at=now - timedelta(hours=2))
            Material.objects.filter(pk=m_newer.pk).update(created_at=now - timedelta(hours=1))

            self.client.force_login(self.alice)
            orm_resp = self.client.get(reverse("home"), {"q": "TieDoc", "sort": "document_date"})
            orm_ids = [item.pk for item in orm_resp.context["page_obj"]]
            self.assertEqual(orm_ids, [m_earlier_date.pk, m_newer.pk, m_older.pk])

            mock_resp = MagicMock()
            mock_resp.json.return_value = {"hits": [{"id": m_older.pk}, {"id": m_newer.pk}, {"id": m_earlier_date.pk}]}
            mock_resp.raise_for_status.return_value = None
            with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=mock_resp):
                meili_resp = self.client.get(reverse("home"), {"q": "TieDoc", "sort": "document_date"})
            meili_ids = [item.pk for item in meili_resp.context["page_obj"]]
            self.assertEqual(meili_ids, orm_ids)

    def test_search_service_helpers_meili_fallback_no_group_and_home_filters(self):
        cat = MaterialCategory.objects.create(name="T5分类")
        coll = MaterialCollection.objects.create(name="T5集合", created_by=self.alice)
        coll.groups.add(self.g1)
        journal = Journal.objects.create(name="T5 Journal", abbreviation="T5J")
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            pub = Material.objects.create(
                title="Meili Parity Paper",
                uploaded_by=self.alice,
                folder=self.f1,
                category=cat,
                record_type=Material.RecordType.PUBLICATION,
            )
            pub.groups.add(self.g1)
            pub.collections.add(coll)
            ver = create_version(
                material=pub, uploaded_file=SimpleUploadedFile("p.pdf", b"%PDF-1.4"), user=self.alice, version_number=1
            )
            pub.current_version = ver
            pub.save()
            PublicationMetadata.objects.create(
                material=pub,
                authors="Lin Wei",
                publication_date=date(2024, 5, 10),
                publication_year=2024,
                journal=journal,
                journal_name="T5 Journal",
                volume="9",
                issue="2",
                doi="10.1234/t5",
            )

            with override_settings(MEILI_MASTER_KEY="secret-key"):
                self.assertEqual(_headers()["Authorization"], "Bearer secret-key")

            with override_settings(MEILI_ENABLED=True):
                self.assertEqual(list(search_materials(self.nogroup, "Meili")), [])
                with patch("library.search.requests.post", side_effect=requests_connection_error()):
                    self.assertEqual(list(search_materials(self.alice, "Meili")), [pub])

                # ensure_index, update_index_settings, _wait_for_task, index_version, index_versions
                created_resp = MagicMock(status_code=202)
                created_resp.json.return_value = {"taskUid": 7}
                task_ok = MagicMock()
                task_ok.json.return_value = {"status": "succeeded"}
                with (
                    patch("library.search.requests.post", return_value=created_resp),
                    patch("library.search.requests.get", return_value=task_ok),
                ):
                    ensure_index()

                # Meilisearch assigns taskUid=0 to the very first task; ensure_index must still wait
                zero_resp = MagicMock(status_code=202)
                zero_resp.json.return_value = {"taskUid": 0}
                with (
                    patch("library.search.requests.post", return_value=zero_resp),
                    patch("library.search.requests.get", return_value=task_ok) as get_zero,
                ):
                    ensure_index()
                    get_zero.assert_called_once()

                # Meilisearch v1.x returns 202 + async task failed(index_already_exists) when index exists
                task_exists = MagicMock()
                task_exists.json.return_value = {
                    "status": "failed",
                    "error": {"code": "index_already_exists", "message": "Index already exists."},
                }
                with (
                    patch("library.search.requests.post", return_value=created_resp),
                    patch("library.search.requests.get", return_value=task_exists),
                ):
                    ensure_index()

                # Other async task failures must still propagate as HTTPError
                task_other_fail = MagicMock()
                task_other_fail.json.return_value = {
                    "status": "failed",
                    "error": {"code": "invalid_index_uid", "message": "Invalid uid."},
                }
                with (
                    patch("library.search.requests.post", return_value=created_resp),
                    patch("library.search.requests.get", return_value=task_other_fail),
                ):
                    with self.assertRaises(requests.HTTPError):
                        ensure_index()

                patch_resp = MagicMock()
                patch_resp.json.return_value = {"taskUid": 8}
                with patch("library.search.requests.patch", return_value=patch_resp):
                    self.assertEqual(update_index_settings(), 8)
                with patch("library.search.requests.patch", side_effect=requests.ConnectionError("down")):
                    with self.assertRaises(requests.ConnectionError):
                        update_index_settings()

                task_fail = MagicMock()
                task_fail.json.return_value = {"status": "failed", "error": {"message": "boom"}}
                with patch("library.search.requests.get", return_value=task_fail):
                    with self.assertRaises(requests.HTTPError):
                        _wait_for_task(8, timeout=5)
                with patch("library.search.requests.get", return_value=MagicMock(json=lambda: {"status": "enqueued"})):
                    with self.assertRaises(requests.Timeout):
                        _wait_for_task(8, timeout=0)

                existing_resp = MagicMock(status_code=409)
                with (
                    patch("library.search.requests.post", return_value=existing_resp),
                    patch("library.search.requests.put", side_effect=requests_connection_error()),
                ):
                    index_version(ver)
                    index_versions([ver.pk])

                with patch("library.services.search.ensure_index", side_effect=requests_connection_error()):
                    index_versions([ver.pk])

            mock_resp = MagicMock()
            mock_resp.json.return_value = {"hits": [{"id": pub.pk}]}
            mock_resp.raise_for_status.return_value = None
            today = timezone.localdate().isoformat()
            self.client.force_login(self.alice)
            with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=mock_resp):
                resp = self.client.get(
                    reverse("home"),
                    {
                        "q": "Meili",
                        "type": "pdf",
                        "category": str(cat.pk),
                        "group": str(self.g1.pk),
                        "uploader": str(self.alice.pk),
                        "after": today,
                        "before": today,
                        "collection": str(coll.pk),
                        "record_type": "publication",
                        "document_after": "2024-01-01",
                        "document_before": "2024-12-31",
                        "author": "Lin Wei",
                        "journal": "T5 Journal",
                        "year": "2024",
                        "volume": "9",
                        "issue": "2",
                        "doi": "10.1234/t5",
                        "sort": "created_at",
                    },
                )
            self.assertEqual([m.pk for m in resp.context["page_obj"]], [pub.pk])

    def test_auth_reset_password_boundaries_ip_throttle_proxy_and_next_redirect(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("reset_member_password", args=[self.superuser.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("reset_member_password", args=[self.superuser.pk])).status_code, 404)
        self.assertRedirects(
            self.client.get(reverse("reset_member_password", args=[self.staff.pk])),
            reverse("personal_settings"),
        )
        self.client.logout()

        with override_settings(
            TRUSTED_PROXY_CIDRS=["invalid-cidr", "10.0.0.0/8"],
            LOGIN_THROTTLE_LIMIT=100,
            LOGIN_THROTTLE_IP_LIMIT=3,
        ):
            for i in range(3):
                self.client.post(
                    reverse("login"),
                    {"username": f"user_{i}", "password": "wrong"},
                    REMOTE_ADDR="10.0.0.5",
                    HTTP_X_REAL_IP="203.0.113.55",
                )
            self.assertEqual(
                AuditLog.objects.filter(action="login.failure").order_by("-pk").first().details["remote_ip"],
                "203.0.113.55",
            )
            blocked = self.client.post(
                reverse("login"),
                {"username": "another_user", "password": "wrong"},
                REMOTE_ADDR="10.0.0.5",
                HTTP_X_REAL_IP="203.0.113.55",
            )
            self.assertEqual(blocked.status_code, 429)

        # ?next= safe vs unsafe host on login
        unsafe_login = self.client.post(
            f"{reverse('login')}?next=https://evil.example/steal",
            {"username": self.alice.username, "password": "Safe-password-!2026"},
        )
        self.assertRedirects(unsafe_login, reverse("home"), fetch_redirect_response=False)
        self.client.logout()
        safe_login = self.client.post(
            f"{reverse('login')}?next=/publications/",
            {"username": self.alice.username, "password": "Safe-password-!2026"},
        )
        self.assertRedirects(safe_login, "/publications/", fetch_redirect_response=False)

    def test_management_groups_journals_categories_and_collections_boundaries(self):
        pub_group = ArchiveGroup.objects.create(name="公共资料", is_public=True)
        existing_journal = Journal.objects.create(name="Nature Photonics", abbreviation="Nat. Photonics")
        coll_g2 = MaterialCollection.objects.create(name="G2集合", created_by=self.bob)
        coll_g2.groups.add(self.g2)

        # JournalForm case/whitespace collision
        dup_form = JournalForm(data={"name": "  nature   photonics ", "abbreviation": "NP", "is_active": "on"})
        self.assertFalse(dup_form.is_valid())
        self.assertIn("name", dup_form.errors)
        edit_same = JournalForm(
            data={"name": "Nature Photonics", "abbreviation": "NP", "is_active": "on"}, instance=existing_journal
        )
        self.assertTrue(edit_same.is_valid())

        # manage_collections unauthorized edit (404) for alice who is not manager of g2
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse("edit_collection", args=[coll_g2.pk])).status_code, 404)

        # manage_groups create/edit & is_public metadata-only edit guard, manage_journals, manage_categories, empty collection groups
        self.client.force_login(self.staff)
        orig_pub_name = pub_group.name
        pub_guard = self.client.post(
            reverse("edit_managed_group", args=[pub_group.pk]),
            {"name": "改公共", "description": "允许改名与简介", "members": [self.alice.pk], "is_active": ""},
        )
        self.assertRedirects(pub_guard, reverse("manage_groups"), fetch_redirect_response=False)
        pub_group.refresh_from_db()
        self.assertEqual(pub_group.name, "改公共")
        self.assertEqual(pub_group.description, "允许改名与简介")
        self.assertTrue(pub_group.is_public)
        self.assertTrue(pub_group.is_active)
        self.assertEqual(pub_group.members.count(), 0)
        # Restore original public group name
        self.client.post(
            reverse("edit_managed_group", args=[pub_group.pk]),
            {"name": orig_pub_name, "description": ""},
        )
        self.assertRedirects(
            self.client.post(
                reverse("manage_groups"),
                {"name": "新课题组", "description": "desc", "members": [self.alice.pk], "is_active": "on"},
            ),
            reverse("manage_groups"),
            fetch_redirect_response=False,
        )
        self.assertTrue(ArchiveGroup.objects.filter(name="新课题组").exists())

        self.assertRedirects(
            self.client.post(reverse("manage_journals"), {"name": "Science", "abbreviation": "Sci", "is_active": "on"}),
            reverse("manage_journals"),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.post(reverse("manage_categories"), {"name": "T5分类新", "is_active": "on"}),
            reverse("manage_categories"),
            fetch_redirect_response=False,
        )
        empty_coll = self.client.post(reverse("manage_collections"), {"name": "无组集合", "description": ""})
        self.assertEqual(empty_coll.status_code, 200)
        self.assertIn("groups", empty_coll.context["form"].errors)

    def test_create_version_integrity_race_batch_folders_folder_action_uploads_and_bulk(self):
        coll_g2 = MaterialCollection.objects.create(name="G2UploadColl", created_by=self.bob)
        coll_g2.groups.add(self.g2)

        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            shared = b"identical-race-payload"
            orig_filter = StoredFile.objects.filter
            injected = False

            def race_filter(**kwargs):
                nonlocal injected
                if not injected and "sha256" in kwargs:
                    injected = True
                    StoredFile.objects.create(
                        sha256=kwargs["sha256"],
                        file=SimpleUploadedFile(kwargs["sha256"], shared),
                        file_size=len(shared),
                    )
                    return orig_filter(pk=-1)
                return orig_filter(**kwargs)

            mat = Material.objects.create(title="并发去重", uploaded_by=self.alice, folder=self.f1)
            mat.groups.add(self.g1)
            with patch.object(StoredFile.objects, "filter", side_effect=race_filter):
                ver = create_version(
                    material=mat, uploaded_file=SimpleUploadedFile("r.txt", shared), user=self.alice, version_number=1
                )
            mat.current_version = ver
            mat.save()
            self.assertEqual(len(list(Path(ver.original_file.path).parent.iterdir())), 1)

            # batch_folders GET -> 404, invalid operation, cross-group download & move guard
            self.client.force_login(self.staff)
            self.assertEqual(self.client.get(reverse("batch_folders")).status_code, 404)
            bad_op = self.client.post(
                reverse("batch_folders"), {"folders": [self.f1.pk], "operation": "nope", "confirmed": "yes"}
            )
            self.assertEqual(bad_op.status_code, 200)
            self.assertIn("请选择移动、删除或下载操作", bad_op.context["error"])

            dl = self.client.post(
                reverse("batch_folders"), {"folders": [self.f1.pk, self.f2.pk], "operation": "download"}
            )
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl["Content-Type"], "application/zip")
            dl.close()

            f3 = Folder.objects.create(group=self.g1, name="同组目标", created_by=self.staff)
            mv = self.client.post(
                reverse("batch_folders"),
                {"folders": [self.f1.pk, self.f2.pk], "operation": "move", "parent": f3.pk, "confirmed": "yes"},
            )
            self.assertEqual(mv.status_code, 200)
            self.assertIn("仅限同一项目", mv.context["error"])

            # folder_action move-to-root
            child = Folder.objects.create(group=self.g1, parent=self.f1, name="可移回根目录", created_by=self.staff)
            mv_root = self.client.post(
                reverse("folder_move", args=[self.g1.pk, child.pk]),
                {"name": "可移回根目录", "parent": ""},
            )
            self.assertRedirects(mv_root, reverse("folder_browse", args=[self.g1.pk, child.pk]))
            child.refresh_from_db()
            self.assertIsNone(child.parent_id)

            # parse_bibtex HTTP 400 + upload collection/folder mismatch & 1 GB cap
            bad_bib = self.client.post(reverse("parse_bibtex"), {"bibtex": "not-bibtex"})
            self.assertEqual(bad_bib.status_code, 400)

            bad_coll_up = self.client.post(
                reverse("upload"),
                {
                    "record_type": "material",
                    "groups": [str(self.g1.pk)],
                    "collections": [str(coll_g2.pk)],
                    "files": SimpleUploadedFile("c.txt", b"hello"),
                },
            )
            self.assertEqual(bad_coll_up.status_code, 200)
            self.assertIn("collections", bad_coll_up.context["form"].errors)

            bad_folder_up = self.client.post(
                reverse("upload"),
                {
                    "record_type": "material",
                    "folder": str(self.f1.pk),
                    "groups": [str(self.g2.pk)],
                    "files": SimpleUploadedFile("f.txt", b"hello"),
                },
            )
            self.assertEqual(bad_folder_up.status_code, 200)
            self.assertIn("groups", bad_folder_up.context["form"].errors)

            with override_settings(MAX_BATCH_UPLOAD_SIZE=2):
                cap_up = self.client.post(
                    reverse("upload"),
                    {
                        "record_type": "material",
                        "groups": [str(self.g1.pk)],
                        "files": SimpleUploadedFile("big.txt", b"12345"),
                    },
                )
                self.assertEqual(cap_up.status_code, 200)
                self.assertIn("1 GB 上限", cap_up.content.decode())

            # bulk_materials: no-version, 1 GB cap, missing-blob OSError
            m_nover = Material.objects.create(title="无版本", uploaded_by=self.staff, folder=self.f1)
            m_nover.groups.add(self.g1)
            nover_resp = self.client.post(
                reverse("bulk_materials"), {"materials": [str(m_nover.pk)], "action": "download"}
            )
            self.assertEqual(nover_resp.status_code, 200)
            self.assertIn("没有可下载版本", nover_resp.context["error"])

            ver.file_size = 1024**3 + 1
            ver.save(update_fields=["file_size"])
            cap_bulk = self.client.post(reverse("bulk_materials"), {"materials": [str(mat.pk)], "action": "download"})
            self.assertEqual(cap_bulk.status_code, 200)
            self.assertIn("1 GB", cap_bulk.context["error"])

            ver.file_size = len(shared)
            ver.save(update_fields=["file_size"])
            Path(ver.original_file.path).unlink()
            miss_bulk = self.client.post(reverse("bulk_materials"), {"materials": [str(mat.pk)], "action": "download"})
            self.assertEqual(miss_bulk.status_code, 200)
            self.assertIn("暂时无法读取", miss_bulk.context["error"])

    def test_tasks_and_helpers_edge_cases(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            # _is_docx zip-bomb & BadZipFile
            bad_zip = Path(directory) / "bad.docx"
            bad_zip.write_bytes(b"not-a-zip")
            self.assertFalse(_is_docx(bad_zip))

            huge_zip = Path(directory) / "huge.docx"
            with zipfile.ZipFile(huge_zip, "w") as zf:
                zf.writestr("word/document.xml", "<doc/>")
            fake_infos = [MagicMock(filename="word/document.xml", file_size=300_000_000)]
            with patch("library.services.tasks.zipfile.ZipFile") as mock_zf:
                mock_zf.return_value.__enter__.return_value.infolist.return_value = fake_infos
                self.assertFalse(_is_docx(huge_zip))

            # process_version PNG READY + DOCX preview failure fallback
            buf = io.BytesIO()
            Image.new("RGB", (2, 2), color=(1, 2, 3)).save(buf, format="PNG")
            m_png = Material.objects.create(title="任务PNG", uploaded_by=self.alice, folder=self.f1)
            m_png.groups.add(self.g1)
            v_png = create_version(
                material=m_png,
                uploaded_file=SimpleUploadedFile("ok.png", buf.getvalue()),
                user=self.alice,
                version_number=1,
            )
            m_png.current_version = v_png
            m_png.save()
            self.assertEqual(process_version(v_png.pk), MaterialVersion.Status.READY)
            v_png.refresh_from_db()
            self.assertEqual(v_png.content_type, "image/png")

            from docx import Document as DocxDocument

            docx_buf = io.BytesIO()
            doc = DocxDocument()
            doc.add_paragraph("T5 docx content")
            doc.save(docx_buf)
            m_docx = Material.objects.create(title="任务DOCX", uploaded_by=self.alice, folder=self.f1)
            m_docx.groups.add(self.g1)
            v_docx = create_version(
                material=m_docx,
                uploaded_file=SimpleUploadedFile("ok.docx", docx_buf.getvalue()),
                user=self.alice,
                version_number=1,
            )
            m_docx.current_version = v_docx
            m_docx.save()
            with patch("library.services.tasks._create_docx_preview", side_effect=RuntimeError("no lo")):
                self.assertEqual(process_version(v_docx.pk), MaterialVersion.Status.READY)
            v_docx.refresh_from_db()
            self.assertIn("暂不可用", v_docx.error_message)

            # _enqueue_processing sync & async failure fallbacks
            batch = UploadBatch.objects.create(created_by=self.alice, title="b")
            m_fail = Material.objects.create(
                title="任务失败", uploaded_by=self.alice, folder=self.f1, upload_batch=batch
            )
            m_fail.groups.add(self.g1)
            v_fail = create_version(
                material=m_fail, uploaded_file=SimpleUploadedFile("f.txt", b"x"), user=self.alice, version_number=1
            )
            UploadBatchItem.objects.create(batch=batch, material=m_fail, original_name="f.txt")

            with (
                override_settings(DEV_SYNC_FILE_PROCESSING=True),
                patch("library.services.tasks.process_version", side_effect=RuntimeError("boom")),
            ):
                _enqueue_processing(v_fail.pk)
            v_fail.refresh_from_db()
            self.assertEqual(v_fail.status, MaterialVersion.Status.FAILED)

            with (
                override_settings(DEV_SYNC_FILE_PROCESSING=False),
                patch("django_rq.enqueue", side_effect=RuntimeError("redis down")),
            ):
                _enqueue_processing(v_fail.pk)
            v_fail.refresh_from_db()
            self.assertIn("后台处理服务暂不可用", v_fail.error_message)

    def test_management_commands_bootstrap_admin_configure_and_rebuild(self):
        # bootstrap_admin: create, idempotent, non-superuser conflict
        with patch(
            "library.management.commands.bootstrap_admin.getpass",
            side_effect=["StrongAdmin!2026", "StrongAdmin!2026"],
        ):
            out1 = io.StringIO()
            call_command("bootstrap_admin", stdout=out1)
            self.assertIn("管理员账户 admin 已创建", out1.getvalue())
            self.assertIn("公共资料分组已创建", out1.getvalue())

        out2 = io.StringIO()
        call_command("bootstrap_admin", stdout=out2)
        self.assertIn("admin 管理员已存在", out2.getvalue())

        get_user_model().objects.filter(username="admin").update(is_superuser=False)
        with self.assertRaises(CommandError):
            call_command("bootstrap_admin", stdout=io.StringIO())

        # configure_search: success & error
        with (
            patch("library.management.commands.configure_search.ensure_index"),
            patch("library.management.commands.configure_search.update_index_settings", return_value=12),
            patch("library.management.commands.configure_search._wait_for_task"),
        ):
            out_cfg = io.StringIO()
            call_command("configure_search", stdout=out_cfg)
            self.assertIn("搜索索引已配置", out_cfg.getvalue())

        with patch("library.management.commands.configure_search.ensure_index", side_effect=RuntimeError("down")):
            with self.assertRaises(CommandError):
                call_command("configure_search", stdout=io.StringIO())

        # rebuild_search_index: batch & error
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat = Material.objects.create(title="重建索引资料", uploaded_by=self.alice, folder=self.f1)
            mat.groups.add(self.g1)
            ver = create_version(
                material=mat, uploaded_file=SimpleUploadedFile("idx.txt", b"hello"), user=self.alice, version_number=1
            )
            mat.current_version = ver
            mat.save()

            del_resp = MagicMock()
            del_resp.json.return_value = {"taskUid": 1}
            put_resp = MagicMock()
            put_resp.json.return_value = {"taskUid": 2}
            with (
                patch("library.management.commands.rebuild_search_index.ensure_index"),
                patch("library.management.commands.rebuild_search_index.update_index_settings", return_value=3),
                patch("library.management.commands.rebuild_search_index._wait_for_task"),
                patch("library.management.commands.rebuild_search_index.requests.delete", return_value=del_resp),
                patch("library.management.commands.rebuild_search_index.requests.put", return_value=put_resp),
            ):
                out_rb = io.StringIO()
                call_command("rebuild_search_index", stdout=out_rb)
                self.assertIn("已将 1 条资料提交至搜索索引", out_rb.getvalue())

            with patch(
                "library.management.commands.rebuild_search_index.ensure_index",
                side_effect=requests_connection_error(),
            ):
                with self.assertRaises(CommandError):
                    call_command("rebuild_search_index", stdout=io.StringIO())


def requests_connection_error():
    import requests

    return requests.ConnectionError("down")
