from __future__ import annotations

import io
import json
from pathlib import Path
import re
import tempfile
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialVersion,
    PublicationMetadata,
    UserAccountState,
)
from library.services.bibliography import (
    _single_author_variants,
    build_author_filter_q,
    build_authors_search_text,
    infer_author_role,
    publication_matches_author,
)
from library.services.journal_rankings import load_builtin_rankings, match_builtin_ranking

User = get_user_model()


def _make_docm_bytes(*, with_vba: bool = True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types></Types>")
        zf.writestr("word/document.xml", "<document><body>hello</body></document>")
        if with_vba:
            zf.writestr("word/vbaProject.bin", b"dummy-macro-payload")
    return buf.getvalue()


class AuthorInitialVariantsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="bib_init_user", password="Password123!", is_staff=True)
        UserAccountState.objects.create(user=cls.user, must_change_password=False)
        cls.group = ArchiveGroup.objects.create(
            name="Bib Initial Group",
            is_public=True,
            publication_author_rules={
                "first_authors": ["Alice Chen"],
                "member_aliases": {"Alice Chen": ["A. Chen", "Chen, Alice"]},
            },
        )
        cls.group.members.add(cls.user)

        cls.mat_peng = Material.objects.create(
            title="Evolutionary UAV Routing",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=cls.user,
        )
        cls.mat_peng.groups.add(cls.group)
        cls.pub_peng = PublicationMetadata.objects.create(
            material=cls.mat_peng,
            authors="Peng, Chao and Liu, Hai-Lin and Goodman, Erik D.",
            publication_year=2025,
        )

        cls.mat_alice_peng = Material.objects.create(
            title="Unrelated Peng Paper",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=cls.user,
        )
        cls.mat_alice_peng.groups.add(cls.group)
        cls.pub_alice_peng = PublicationMetadata.objects.create(
            material=cls.mat_alice_peng,
            authors="Alice Peng",
            publication_year=2025,
        )

    def test_single_author_variants_generates_english_initial_abbreviations(self):
        for author_input in ("Chao Peng", "Peng, Chao"):
            variants = _single_author_variants(author_input)
            self.assertIn("chao peng", variants)
            self.assertIn("peng chao", variants)
            self.assertIn("c. peng", variants)
            self.assertIn("c peng", variants)
            self.assertIn("peng c", variants)
            self.assertIn("peng, c.", variants)

        liu_variants = _single_author_variants("Liu, Hai-Lin")
        for expected in ("hai-lin liu", "liu hai-lin", "h. liu", "h liu", "liu h", "h. l. liu", "hl liu", "h-l liu"):
            self.assertIn(expected, liu_variants)

        goodman_variants = _single_author_variants("Erik D. Goodman")
        for expected in (
            "erik d goodman",
            "erik goodman",
            "e. goodman",
            "e goodman",
            "goodman e",
            "e. d. goodman",
            "ed goodman",
        ):
            self.assertIn(expected, goodman_variants)

        search_text = build_authors_search_text("Chao Peng and Hai-Lin Liu")
        self.assertIn("c. peng", search_text)
        self.assertIn("peng c", search_text)
        self.assertIn("h. l. liu", search_text)

    def test_author_queries_match_initial_variants_without_false_role_promotion(self):
        for query in ("C. Peng", "C Peng", "Peng C", "Peng, C.", "H.-L. Liu", "HL Liu", "E. D. Goodman"):
            with self.subTest(query=query):
                self.assertTrue(publication_matches_author(self.pub_peng, query))
                matched_pks = set(Material.objects.filter(build_author_filter_q(query)).values_list("pk", flat=True))
                self.assertIn(self.mat_peng.pk, matched_pks)
                self.assertNotIn(self.mat_alice_peng.pk, matched_pks)

        client = Client()
        client.force_login(self.user)
        for route_name in ("publications", "home"):
            resp = client.get(reverse(route_name), {"author": "C. Peng"})
            self.assertEqual(resp.status_code, 200)
            pks = [m.pk for m in resp.context["page_obj"]]
            self.assertEqual(pks, [self.mat_peng.pk])

        # infer_author_role must NOT conflate "Amy Chen" with "Alice Chen" via initial "a chen"
        self.assertEqual(infer_author_role("Amy Chen and Other", group=self.group), "")
        self.assertEqual(infer_author_role("A. Chen and Other", group=self.group), "first")


class JournalCatalogAdditionsAndSyncTests(TestCase):
    def test_builtin_catalog_includes_missing_active_venues_and_sync_is_idempotent(self):
        catalog = load_builtin_rankings()
        for entry in catalog["entries"]:
            self.assertIn("name", entry)
            self.assertIn("aliases", entry)
            self.assertIsInstance(entry["aliases"], list)

        expected_queries = [
            ("IJPRAI", "International Journal of Pattern Recognition and Artificial Intelligence", "0218-0014"),
            ("Animals", "Animals", "2076-2615"),
            ("Animals (Basel)", "Animals", "2076-2615"),
            ("地球信息科学学报", "地球信息科学学报", "1560-8999"),
            ("JGIS", "地球信息科学学报", "1560-8999"),
            ("Journal of Geo-information Science", "地球信息科学学报", "1560-8999"),
            ("Drones", "Drones", "2504-446X"),
            ("Remote Sensing", "Remote Sensing", "2072-4292"),
            ("IEEE GRSL", "IEEE Geoscience and Remote Sensing Letters", "1545-598X"),
            ("IEEE TAES", "IEEE Transactions on Aerospace and Electronic Systems", "0018-9251"),
            ("电子学报", "电子学报", "0372-2112"),
            ("模式识别与人工智能", "模式识别与人工智能", "1003-6059"),
            ("遥感学报", "遥感学报", "1007-4619"),
            ("测绘学报", "测绘学报", "1001-1595"),
            ("控制与决策", "控制与决策", "1001-0920"),
        ]
        for query, expected_name, expected_issn in expected_queries:
            with self.subTest(query=query):
                hit = match_builtin_ranking(query)
                self.assertIsNotNone(hit, f"Missing catalog match for {query!r}")
                self.assertEqual(hit["name"], expected_name)
                self.assertEqual(hit["issn"], expected_issn)

        out1 = io.StringIO()
        call_command("sync_journal_rankings", stdout=out1)
        self.assertIn("Sync complete", out1.getvalue())
        self.assertTrue(Journal.objects.filter(name="地球信息科学学报", is_active=True).exists())
        self.assertTrue(Journal.objects.filter(abbreviation="IJPRAI", is_active=True).exists())
        self.assertTrue(Journal.objects.filter(name="Animals", is_active=True).exists())

        out2 = io.StringIO()
        call_command("sync_journal_rankings", stdout=out2)
        self.assertIn("created=0, updated=0", out2.getvalue())


class BackfillSecurityFlagsAndSystemStatsTests(TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name))
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.admin = User.objects.create_user(
            username="sec_backfill_admin",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.admin, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="Backfill Security Group", is_active=True)
        self.group.members.add(self.admin)
        self.folder = Folder.objects.create(group=self.group, name="Docs", created_by=self.admin)

    def _create_version(
        self,
        *,
        title: str,
        filename: str,
        payload: bytes,
        security_flags: dict | None = None,
        deleted: bool = False,
        remove_blob: bool = False,
    ) -> MaterialVersion:
        mat = Material.objects.create(
            title=title,
            folder=self.folder,
            uploaded_by=self.admin,
        )
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(filename, payload, content_type="application/octet-stream"),
            original_name=filename,
            extension=Path(filename).suffix.lower(),
            file_size=len(payload),
            sha256="a" * 64,
            extracted_text="existing extracted text",
            security_flags=dict(security_flags) if security_flags is not None else {},
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        if deleted:
            from django.utils import timezone

            Material.objects.filter(pk=mat.pk).update(deleted_at=timezone.now(), deleted_by=self.admin)
        if remove_blob:
            Path(ver.original_file.path).unlink(missing_ok=True)
        return ver

    def test_backfill_dry_run_never_writes_db_and_live_run_backfills_losslessly(self):
        v_clean = self._create_version(
            title="Clean PDF",
            filename="clean.pdf",
            payload=b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
        )
        v_warn = self._create_version(
            title="JS PDF",
            filename="js_action.pdf",
            payload=b"%PDF-1.4\n/JavaScript (app.alert(1))\n%%EOF\n",
        )
        v_macro = self._create_version(
            title="Macro Docm",
            filename="macro.docm",
            payload=_make_docm_bytes(with_vba=True),
        )
        v_already = self._create_version(
            title="Already Scanned",
            filename="done.txt",
            payload=b"already scanned",
            security_flags={"risk_level": "clean", "custom_marker": True},
        )
        v_deleted_unscanned = self._create_version(
            title="Deleted Unscanned",
            filename="deleted.txt",
            payload=b"deleted but unscanned",
            deleted=True,
        )
        v_missing = self._create_version(
            title="Missing Blob",
            filename="missing.pdf",
            payload=b"%PDF-1.4\n%%EOF\n",
            remove_blob=True,
        )

        # Invalid option values raise CommandError
        with self.assertRaises(CommandError):
            call_command("backfill_security_flags", "--batch-size=0")
        with self.assertRaises(CommandError):
            call_command("backfill_security_flags", "--limit=0")

        # 1) /system/ reports accurate active (4) and all (5) unscanned counts within SQL budget & Strict CSP
        client = Client()
        client.force_login(self.admin)
        with CaptureQueriesContext(connection) as sys_queries:
            sys_resp = client.get(reverse("system_status"))
        self.assertEqual(sys_resp.status_code, 200)
        self.assertLessEqual(len(sys_queries), 20)
        self.assertEqual(sys_resp.context["unscanned_active_version_count"], 4)
        self.assertEqual(sys_resp.context["unscanned_version_count"], 5)
        html_before = sys_resp.content.decode("utf-8")
        self.assertIn("内容安全扫描覆盖", html_before)
        self.assertIn("待回扫 4 / 5", html_before)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html_before, re.IGNORECASE))
        self.assertIsNone(re.search(r"\sstyle\s*=", html_before, re.IGNORECASE))

        # 2) --dry-run MUST NEVER execute any INSERT/UPDATE/DELETE queries
        audit_before = AuditLog.objects.count()
        out_dry = io.StringIO()
        err_dry = io.StringIO()
        with (
            override_settings(CLAMAV_HOST="", UPLOAD_BLOCK_MACROS=True),
            CaptureQueriesContext(connection) as dry_queries,
        ):
            call_command("backfill_security_flags", "--dry-run", "--json", stdout=out_dry, stderr=err_dry)

        write_sqls = [
            q["sql"] for q in dry_queries if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(write_sqls, [], f"--dry-run performed DB writes: {write_sqls}")
        self.assertEqual(AuditLog.objects.count(), audit_before)

        dry_summary = json.loads(out_dry.getvalue())
        self.assertTrue(dry_summary["dry_run"])
        self.assertEqual(dry_summary["total_unscanned"], 5)
        self.assertEqual(dry_summary["scanned"], 5)
        self.assertEqual(dry_summary["updated"], 0)
        self.assertEqual(dry_summary["clean"], 2)  # v_clean + v_deleted_unscanned
        self.assertEqual(dry_summary["blocked"], 2)  # v_warn + v_macro when UPLOAD_BLOCK_MACROS=True
        self.assertEqual(dry_summary["missing"], 1)  # v_missing

        for v in (v_clean, v_warn, v_macro, v_deleted_unscanned, v_missing):
            v.refresh_from_db()
            self.assertEqual(v.security_flags, {})

        # 3) Live run with --limit=1 --active-only only updates 1 active row
        out_limit = io.StringIO()
        with override_settings(CLAMAV_HOST="", UPLOAD_BLOCK_MACROS=False):
            call_command(
                "backfill_security_flags",
                "--active-only",
                "--limit=1",
                "--batch-size=1",
                stdout=out_limit,
            )
        self.assertIn("updated=1", out_limit.getvalue())
        v_clean.refresh_from_db()
        self.assertEqual(v_clean.security_flags.get("risk_level"), "clean")
        self.assertEqual(v_clean.extracted_text, "existing extracted text")
        v_warn.refresh_from_db()
        self.assertEqual(v_warn.security_flags, {})

        # 4) Full live run backfills remaining warning, blocked, and deleted rows losslessly
        out_live = io.StringIO()
        err_live = io.StringIO()
        with override_settings(CLAMAV_HOST="", UPLOAD_BLOCK_MACROS=True):
            call_command("backfill_security_flags", "--batch-size=2", stdout=out_live, stderr=err_live)
        self.assertIn("updated=3", out_live.getvalue())
        self.assertIn("missing=1", out_live.getvalue())
        self.assertIn("Missing blob", err_live.getvalue())

        v_warn.refresh_from_db()
        self.assertTrue(v_warn.security_flags.get("pdf_js"))
        self.assertEqual(v_warn.security_flags.get("risk_level"), "blocked")

        v_macro.refresh_from_db()
        self.assertTrue(v_macro.security_flags.get("has_macro"))
        self.assertEqual(v_macro.security_flags.get("risk_level"), "blocked")

        v_deleted_unscanned.refresh_from_db()
        self.assertEqual(v_deleted_unscanned.security_flags.get("risk_level"), "clean")

        # Already-scanned version was NOT overwritten
        v_already.refresh_from_db()
        self.assertTrue(v_already.security_flags.get("custom_marker"))

        # Audit logs recorded for flagged versions & backfill summary
        self.assertTrue(AuditLog.objects.filter(action="material.security.flagged", object_id=str(v_warn.pk)).exists())
        self.assertTrue(AuditLog.objects.filter(action="system.security.backfill").exists())

        # /system/ now reflects 0 active unscanned and 1 (only missing-blob) total unscanned
        sys_after = client.get(reverse("system_status"))
        self.assertEqual(sys_after.status_code, 200)
        self.assertEqual(sys_after.context["unscanned_active_version_count"], 1)  # v_missing is still unscanned
        self.assertEqual(sys_after.context["unscanned_version_count"], 1)
