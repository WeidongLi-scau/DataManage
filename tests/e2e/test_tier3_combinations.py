"""Opaque-box E2E tests for Tier 3: Cross-Feature Pairwise Combinations (11 tests)."""

from __future__ import annotations

import csv
from datetime import date
import html
import io
from pathlib import Path
import re
import unittest
import xml.etree.ElementTree as ET
import zipfile

import bibtexparser

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_docx_bytes,
    make_pdf_bytes,
    make_text_bytes,
)

ensure_e2e_django()


def _extract_home_titles(html_text: str) -> list[str]:
    return [
        html.unescape(re.sub(r"</?mark[^>]*>", "", t))
        for t in re.findall(
            r'<a class="material-title" href="/materials/\d+/(?:\?origin=[\w.:-]+)?">(.*?)</a>',
            html_text,
            flags=re.DOTALL,
        )
    ]


def _extract_pub_titles(html_text: str) -> list[str]:
    return [
        html.unescape(t)
        for t in re.findall(r'<li><div><a href="/materials/\d+/\?origin=[\w.:-]+">([^<]+)</a>', html_text)
    ]


class Tier3CombinationsTests(unittest.TestCase):
    """Tier 3 pairwise combinatorial tests spanning F1–F7 interactions."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def _new_client(self):
        client = self.server.make_client()
        self.addCleanup(client.close)
        return client

    def test_t3_01_f1_x_f6_admin_reset_forced_change_and_group_collection_boundaries(self) -> None:
        from library.models import AuditLog, UserAccountState

        staff = SeedFactory.create_user("t3_01_staff", is_staff=True, must_change_password=False)
        member_a = SeedFactory.create_user("t3_01_member_a", must_change_password=False)
        member_b = SeedFactory.create_user("t3_01_member_b", must_change_password=False)

        public_group = SeedFactory.seed_public_group("T3_01 Public")
        group_a = SeedFactory.create_group("T3_01 Group A", members=[member_a])
        group_b = SeedFactory.create_group("T3_01 Group B", members=[member_b])
        shared_col = SeedFactory.create_collection("T3_01 Shared Col", groups=[group_a, group_b], created_by=staff)

        pdf_a = make_pdf_bytes("T3_01 A secret payload")
        mat_a, _ = SeedFactory.create_material_with_version(
            title="T3_01 Material A",
            uploaded_by=member_a,
            groups=[group_a],
            collections=[shared_col],
            file_name="t3_01_a.pdf",
            file_bytes=pdf_a,
        )
        mat_pub, _ = SeedFactory.create_material_with_version(
            title="T3_01 Material Pub",
            uploaded_by=staff,
            groups=[public_group],
            file_name="t3_01_pub.txt",
            file_bytes=make_text_bytes("Public body"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="T3_01 Material B",
            uploaded_by=member_b,
            groups=[group_b],
            collections=[shared_col],
            file_name="t3_01_b.pdf",
            file_bytes=make_pdf_bytes("T3_01 B secret payload"),
        )

        old_client = self._new_client()
        staff_client = self._new_client()
        a_client = self._new_client()

        old_client.login(member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        pre_a = old_client.get(f"/materials/{mat_a.pk}/", allow_redirects=False)
        self.assertEqual(pre_a.status_code, 200)
        self.assertIn(mat_a.title, pre_a.text)
        self.assertEqual(
            old_client.get(f"/materials/{mat_b.pk}/", allow_redirects=False).status_code,
            404,
        )

        staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        reset_get = staff_client.get(f"/manage/users/{member_a.pk}/reset-password/", allow_redirects=False)
        self.assertEqual(reset_get.status_code, 200)
        reset_post = staff_client.post(
            f"/manage/users/{member_a.pk}/reset-password/",
            data={},
            allow_redirects=False,
            csrf_from=f"/manage/users/{member_a.pk}/reset-password/",
        )
        self.assertEqual(reset_post.status_code, 200)
        self.assertIn("no-store", reset_post.headers.get("Cache-Control", "").lower())
        pw_match = re.search(r"初始密码：([^\r\n<]+)", reset_post.text)
        self.assertIsNotNone(pw_match)
        generated_pw = html.unescape(pw_match.group(1).strip())
        self.assertGreaterEqual(len(generated_pw), 24)
        self.assertTrue(UserAccountState.objects.get(user=member_a).must_change_password)

        # Old session invalidated by password hash change
        old_after = old_client.get("/", allow_redirects=False)
        self.assertEqual(old_after.status_code, 302)
        self.assertEqual(old_after.headers.get("Location"), "/login/?next=/")

        # Login with reset password -> forced password change across authorized & unauthorized F6 routes
        login_resp = a_client.login(member_a.username, generated_pw, allow_redirects=False)
        self.assertEqual(login_resp.status_code, 302)
        self.assertEqual(login_resp.headers.get("Location"), "/password/change/")

        gated_paths = [
            "/",
            f"/materials/{mat_a.pk}/",
            f"/materials/{mat_a.pk}/download/",
            f"/materials/{mat_a.pk}/preview/",
            f"/materials/{mat_a.pk}/preview/content/",
            f"/materials/{mat_pub.pk}/",
            f"/materials/{mat_b.pk}/",
            f"/projects/{group_a.pk}/",
            "/manage/",
            "/manage/collections/",
            "/upload/",
        ]
        for path in gated_paths:
            resp = a_client.get(path, allow_redirects=False)
            self.assertEqual(resp.status_code, 302, f"Expected forced pw redirect on {path}")
            self.assertEqual(resp.headers.get("Location"), "/password/change/")

        pw_page = a_client.get("/password/change/", allow_redirects=False)
        self.assertEqual(pw_page.status_code, 200)
        self.assertNotIn('<nav class="main-nav"', pw_page.text)
        self.assertNotIn('href="/account/"', pw_page.text)
        self.assertIn('action="/logout/"', pw_page.text)

        health = a_client.get("/health/", allow_redirects=False)
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {"status": "ok", "database": "ok"})

        new_pw = "T3-01-NewStrongPass!2026"
        changed = a_client.change_initial_password(generated_pw, new_pw, allow_redirects=False)
        self.assertEqual(changed.status_code, 302)
        self.assertEqual(changed.headers.get("Location"), "/")
        self.assertFalse(UserAccountState.objects.get(user=member_a).must_change_password)
        self.assertTrue(AuditLog.objects.filter(actor=member_a, action="account.initial_password.changed").exists())

        # Authorized F6 access restored; collection does not leak Group B material
        self.assertEqual(a_client.get(f"/materials/{mat_a.pk}/", allow_redirects=False).status_code, 200)
        dl_a = a_client.get(f"/materials/{mat_a.pk}/download/", allow_redirects=False)
        self.assertEqual(dl_a.status_code, 200)
        self.assertEqual(dl_a.content, pdf_a)
        self.assertEqual(a_client.get(f"/materials/{mat_a.pk}/preview/", allow_redirects=False).status_code, 200)
        self.assertEqual(
            a_client.get(f"/materials/{mat_a.pk}/preview/content/", allow_redirects=False).status_code,
            200,
        )
        self.assertEqual(a_client.get(f"/materials/{mat_pub.pk}/", allow_redirects=False).status_code, 200)

        col_home = a_client.get("/", params={"collection": str(shared_col.pk)}, allow_redirects=False)
        self.assertEqual(col_home.status_code, 200)
        col_titles = _extract_home_titles(col_home.text)
        self.assertIn(mat_a.title, col_titles)
        self.assertNotIn(mat_b.title, col_titles)

        for forbidden_path in (
            f"/materials/{mat_b.pk}/",
            f"/materials/{mat_b.pk}/download/",
            f"/materials/{mat_b.pk}/preview/",
            f"/materials/{mat_b.pk}/preview/content/",
            f"/projects/{group_b.pk}/",
            "/manage/",
            f"/manage/collections/{shared_col.pk}/",
        ):
            self.assertEqual(
                a_client.get(forbidden_path, allow_redirects=False).status_code,
                404,
                f"Expected 404 on {forbidden_path}",
            )

    def test_t3_02_f2_x_f4_dir_upload_rename_move_subtree_zip_disambiguation(self) -> None:
        from library.models import AuditLog, Folder, Material

        member = SeedFactory.create_user("t3_02_member", must_change_password=False)
        group = SeedFactory.create_group("T3_02 Group", members=[member], managers=[member])
        other_group = SeedFactory.create_group("T3_02 Other", members=[member], managers=[member])
        root_src = SeedFactory.create_folder(group, "T3_02_SrcRoot", created_by=member)
        dst_parent = SeedFactory.create_folder(group, "T3_02_DstParent", created_by=member)

        client = self._new_client()
        client.login(member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # Mismatched groups when uploading into folder is rejected cleanly
        mismatch = client.upload_files(
            files=[("directory_files", ("bad.txt", b"x", "text/plain"))],
            folder_id=root_src.pk,
            relative_paths=["bad.txt"],
            data={"folder": str(root_src.pk), "record_type": "material", "groups": [str(other_group.pk)]},
            allow_redirects=False,
        )
        self.assertEqual(mismatch.status_code, 200)
        self.assertIn("目录上传只能使用该目录所属项目的授权", mismatch.text)

        # Directory upload with colliding case-insensitive filenames
        spec_pdf = make_pdf_bytes("T3_02 sub2 spec")
        up_resp = client.upload_files(
            files=[
                ("directory_files", ("report.txt", b"payload-one", "text/plain")),
                ("directory_files", ("report.txt", b"payload-two", "text/plain")),
                ("directory_files", ("Report.TXT", b"payload-three", "text/plain")),
                ("directory_files", ("spec.pdf", spec_pdf, "application/pdf")),
            ],
            folder_id=root_src.pk,
            relative_paths=[
                "bundle/leaf_dup/report.txt",
                "bundle/leaf_dup/report.txt",
                "bundle/leaf_dup/Report.TXT",
                "bundle/leaf_other/spec.pdf",
            ],
            data={"folder": str(root_src.pk), "record_type": "material", "groups": [str(group.pk)]},
            allow_redirects=False,
        )
        self.assertEqual(up_resp.status_code, 302)
        self.assertRegex(up_resp.headers.get("Location", ""), r"^/batches/(\d+)/$")

        bundle = Folder.objects.get(group=group, parent=root_src, name="bundle", deleted_at__isnull=True)
        leaf_dup = Folder.objects.get(group=group, parent=bundle, name="leaf_dup", deleted_at__isnull=True)
        leaf_other = Folder.objects.get(group=group, parent=bundle, name="leaf_other", deleted_at__isnull=True)
        self.assertEqual(Material.objects.filter(folder=leaf_dup, deleted_at__isnull=True).count(), 3)
        self.assertEqual(Material.objects.filter(folder=leaf_other, deleted_at__isnull=True).count(), 1)

        # Rename bundle -> bundle_renamed
        self.assertEqual(
            client.get(f"/projects/{group.pk}/folders/{bundle.pk}/rename/", allow_redirects=False).status_code,
            200,
        )
        ren_resp = client.post(
            f"/projects/{group.pk}/folders/{bundle.pk}/rename/",
            data={"name": "bundle_renamed", "description": "renamed subtree"},
            allow_redirects=False,
        )
        self.assertEqual(ren_resp.status_code, 302)
        self.assertEqual(ren_resp.headers.get("Location"), f"/projects/{group.pk}/files/{bundle.pk}/")
        bundle.refresh_from_db()
        self.assertEqual(bundle.name, "bundle_renamed")

        # Move bundle_renamed -> dst_parent
        self.assertEqual(
            client.get(f"/projects/{group.pk}/folders/{bundle.pk}/move/", allow_redirects=False).status_code,
            200,
        )
        move_resp = client.post(
            f"/projects/{group.pk}/folders/{bundle.pk}/move/",
            data={"name": "bundle_renamed", "parent": str(dst_parent.pk)},
            allow_redirects=False,
        )
        self.assertEqual(move_resp.status_code, 302)
        self.assertEqual(move_resp.headers.get("Location"), f"/projects/{group.pk}/files/{bundle.pk}/")
        bundle.refresh_from_db()
        self.assertEqual(bundle.parent_id, dst_parent.pk)

        src_browse = client.get(f"/projects/{group.pk}/files/{root_src.pk}/", allow_redirects=False)
        dst_browse = client.get(f"/projects/{group.pk}/files/{dst_parent.pk}/", allow_redirects=False)
        self.assertEqual(src_browse.status_code, 200)
        self.assertEqual(dst_browse.status_code, 200)
        src_dir_list = re.search(r'<ul class="directory-folders">.*?</ul>', src_browse.text, re.DOTALL)
        dst_dir_list = re.search(r'<ul class="directory-folders">.*?</ul>', dst_browse.text, re.DOTALL)
        self.assertIsNotNone(src_dir_list)
        self.assertIsNotNone(dst_dir_list)
        self.assertNotIn("bundle_renamed", src_dir_list.group(0))
        self.assertIn("当前目录为空", src_dir_list.group(0))
        self.assertIn("bundle_renamed", dst_dir_list.group(0))

        # Subtree ZIP download & case-insensitive filename disambiguation
        zip_resp = client.get(f"/folders/{dst_parent.pk}/download/", allow_redirects=False)
        self.assertEqual(zip_resp.status_code, 200)
        self.assertEqual(zip_resp.headers.get("Content-Type"), "application/zip")
        self.assertIn("no-store", zip_resp.headers.get("Cache-Control", "").lower())
        self.assertIn("T3_02_DstParent.zip", zip_resp.headers.get("Content-Disposition", ""))

        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            names = zf.namelist()
            for expected_dir in (
                "T3_02_DstParent/",
                "T3_02_DstParent/bundle_renamed/",
                "T3_02_DstParent/bundle_renamed/leaf_dup/",
                "T3_02_DstParent/bundle_renamed/leaf_other/",
            ):
                self.assertIn(expected_dir, names)
            dup_entries = [
                n for n in names if n.startswith("T3_02_DstParent/bundle_renamed/leaf_dup/") and not n.endswith("/")
            ]
            self.assertEqual(len(dup_entries), 3)
            self.assertEqual(len({e.casefold() for e in dup_entries}), 3)
            self.assertEqual(
                {zf.read(e) for e in dup_entries},
                {b"payload-one", b"payload-two", b"payload-three"},
            )
            spec_bytes = zf.read("T3_02_DstParent/bundle_renamed/leaf_other/spec.pdf")
            self.assertEqual(spec_bytes, spec_pdf)

        self.assertTrue(
            AuditLog.objects.filter(actor=member, action="folder.download", object_id=str(dst_parent.pk)).exists()
        )

    def test_t3_03_f2_x_f3_bibtex_upload_active_journal_match_and_search_export(self) -> None:
        from library.models import PublicationMetadata

        member = SeedFactory.create_user("t3_03_member", must_change_password=False)
        group = SeedFactory.create_group("T3_03 Group", members=[member], managers=[member])
        cat = SeedFactory.create_category("T3_03 Pub Cat")
        active_j = SeedFactory.create_journal(
            "IEEE Transactions on Edge Systems", abbreviation="IEEE Trans Edge", is_active=True
        )
        SeedFactory.create_journal("Obsolete Journal", abbreviation="OBS J", is_active=False)

        client = self._new_client()
        client.login(member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        bib_active = make_bibtex_str(
            key="edge2025",
            title="T3_03 Edge Orchestration",
            author="Lin, Tao and Chen, Yu",
            year="2025",
            month="nov",
            journal="IEEE Trans Edge",
            volume="7",
            number="4",
            pages="11--29",
            doi="10.1109/t303.edge.2025",
            url="https://example.org/edge2025",
        )
        parse_ok = client.post(
            "/bibliography/parse/",
            data={"bibtex": bib_active},
            ajax=True,
            csrf_from="/upload/",
            allow_redirects=False,
        )
        self.assertEqual(parse_ok.status_code, 200)
        p_ok = parse_ok.json()
        self.assertEqual(p_ok["journal_id"], active_j.pk)
        self.assertEqual(p_ok["journal_name"], "IEEE Transactions on Edge Systems")
        self.assertEqual(p_ok["publication_year"], 2025)
        self.assertEqual(p_ok["publication_month"], 11)
        self.assertEqual(p_ok["issue"], "4")

        bib_inactive = make_bibtex_str(
            key="obs2024",
            title="T3_03 Obsolete Paper",
            author="Wu, Lei",
            year="2024",
            journal="OBS J",
            doi="10.1109/t303.obs.2024",
        )
        parse_inact = client.post(
            "/bibliography/parse/",
            data={"bibtex": bib_inactive},
            ajax=True,
            csrf_from="/upload/",
            allow_redirects=False,
        )
        self.assertEqual(parse_inact.status_code, 200)
        p_in = parse_inact.json()
        self.assertIsNone(p_in["journal_id"])
        self.assertEqual(p_in["journal_name"], "OBS J")

        up1 = client.upload_files(
            files=[("files", ("edge_paper.pdf", make_pdf_bytes("Edge PDF content"), "application/pdf"))],
            data={
                "record_type": "publication",
                "groups": [str(group.pk)],
                "category": str(cat.pk),
                "title": p_ok["title"],
                "bibtex_raw": bib_active,
                "authors": p_ok["authors"],
                "publication_year": "2025",
                "publication_month": "11",
                "journal_name": "IEEE Trans Edge",
                "volume": "7",
                "issue": "4",
                "pages": "11--29",
                "doi": "10.1109/t303.edge.2025",
                "url": "https://example.org/edge2025",
            },
            allow_redirects=False,
        )
        self.assertEqual(up1.status_code, 302)
        b1_id = int(re.search(r"/batches/(\d+)/", up1.headers["Location"]).group(1))

        up2 = client.upload_files(
            files=[("files", ("obs_paper.pdf", make_pdf_bytes("Obs PDF content"), "application/pdf"))],
            data={
                "record_type": "publication",
                "groups": [str(group.pk)],
                "category": str(cat.pk),
                "title": "T3_03 Obsolete Paper",
                "bibtex_raw": bib_inactive,
                "authors": "Wu, Lei",
                "publication_year": "2024",
                "journal_name": "OBS J",
                "doi": "10.1109/t303.obs.2024",
            },
            allow_redirects=False,
        )
        self.assertEqual(up2.status_code, 302)
        b2_id = int(re.search(r"/batches/(\d+)/", up2.headers["Location"]).group(1))

        pub1_meta = PublicationMetadata.objects.get(material__upload_batch_id=b1_id)
        pub2_meta = PublicationMetadata.objects.get(material__upload_batch_id=b2_id)
        self.assertEqual(pub1_meta.journal_id, active_j.pk)
        self.assertIsNone(pub2_meta.journal_id)
        self.assertEqual(pub2_meta.journal_name, "OBS J")

        # Search & filter parity on / and /publications/
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"journal": "IEEE Transactions on Edge Systems"}).text),
            ["T3_03 Edge Orchestration"],
        )
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "IEEE Transactions on Edge Systems"}).text),
            ["T3_03 Edge Orchestration"],
        )
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"journal": "Obsolete Journal"}).text),
            [],
        )
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"journal": "OBS J"}).text),
            ["T3_03 Obsolete Paper"],
        )
        self.assertEqual(
            _extract_home_titles(
                client.get(
                    "/",
                    params={
                        "author": "Lin, Tao",
                        "year": "2025",
                        "volume": "7",
                        "issue": "4",
                        "doi": "10.1109/t303.edge.2025",
                    },
                ).text
            ),
            ["T3_03 Edge Orchestration"],
        )
        self.assertEqual(
            _extract_pub_titles(
                client.get(
                    "/publications/",
                    params={"journal": "IEEE Transactions on Edge Systems", "year": "2025"},
                ).text
            ),
            ["T3_03 Edge Orchestration"],
        )

        # Exports (csv, xlsx, bib) under active journal filter
        base_params = {"journal": "IEEE Transactions on Edge Systems", "year": "2025"}

        csv_resp = client.get("/publications/", params={**base_params, "format": "csv"}, allow_redirects=False)
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.headers.get("Content-Type", ""))
        self.assertIn("no-store", csv_resp.headers.get("Cache-Control", "").lower())
        self.assertEqual(csv_resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertTrue(csv_resp.content.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 2)
        self.assertIn("T3_03 Edge Orchestration", rows[1])
        self.assertIn("10.1109/t303.edge.2025", rows[1])

        xlsx_resp = client.get("/publications/", params={**base_params, "format": "xlsx"}, allow_redirects=False)
        self.assertEqual(xlsx_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.content)) as zf:
            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        root = ET.fromstring(sheet_xml)
        cell_texts = [el.text for el in root.iter() if el.text]
        self.assertIn("T3_03 Edge Orchestration", cell_texts)
        self.assertNotIn("T3_03 Obsolete Paper", cell_texts)

        bib_resp = client.get("/publications/", params={**base_params, "format": "bib"}, allow_redirects=False)
        self.assertEqual(bib_resp.status_code, 200)
        self.assertIn("bibtex", bib_resp.headers.get("Content-Type", "").lower())
        lib_parsed = bibtexparser.parse_string(bib_resp.text)
        self.assertEqual(len(lib_parsed.entries), 1)
        self.assertEqual(lib_parsed.entries[0]["title"], "T3_03 Edge Orchestration")
        self.assertEqual(lib_parsed.entries[0]["doi"], "10.1109/t303.edge.2025")

    def test_t3_04_f3_x_f6_group_and_collection_isolation_across_search_pubs_and_exports(self) -> None:
        user_a = SeedFactory.create_user("t3_04_user_a", must_change_password=False)
        user_b = SeedFactory.create_user("t3_04_user_b", must_change_password=False)
        staff = SeedFactory.create_user("t3_04_staff", is_staff=True, must_change_password=False)

        public_group = SeedFactory.seed_public_group("T3_04 Public")
        group_a = SeedFactory.create_group("T3_04 Group A", members=[user_a])
        group_b = SeedFactory.create_group("T3_04 Group B", members=[user_b])
        inactive_group = SeedFactory.create_group("T3_04 Inactive", members=[user_a], is_active=False)
        shared_col = SeedFactory.create_collection("T3_04 Shared Col", groups=[group_a, group_b], created_by=staff)

        pub_a, _ = SeedFactory.create_material_with_version(
            title="T3IsoToken_GroupA_Pub",
            uploaded_by=user_a,
            groups=[group_a],
            collections=[shared_col],
            record_type="publication",
            file_name="iso_a.pdf",
            file_bytes=make_pdf_bytes("iso a"),
            pub_kwargs={"authors": "AuthorA", "publication_year": 2025, "doi": "10.1000/iso.a"},
        )
        pub_b, _ = SeedFactory.create_material_with_version(
            title="T3IsoToken_GroupB_Secret",
            uploaded_by=user_b,
            groups=[group_b],
            collections=[shared_col],
            record_type="publication",
            file_name="iso_b.pdf",
            file_bytes=make_pdf_bytes("iso b"),
            pub_kwargs={"authors": "SecretAuthorB", "publication_year": 2025, "doi": "10.1000/iso.b"},
        )
        pub_pub, _ = SeedFactory.create_material_with_version(
            title="T3IsoToken_Public_Pub",
            uploaded_by=staff,
            groups=[public_group],
            record_type="publication",
            file_name="iso_pub.pdf",
            file_bytes=make_pdf_bytes("iso pub"),
            pub_kwargs={"authors": "AuthorPub", "publication_year": 2025, "doi": "10.1000/iso.pub"},
        )
        pub_inact, _ = SeedFactory.create_material_with_version(
            title="T3IsoToken_Inactive_Pub",
            uploaded_by=user_a,
            groups=[inactive_group],
            record_type="publication",
            file_name="iso_inact.pdf",
            file_bytes=make_pdf_bytes("iso inact"),
            pub_kwargs={"authors": "AuthorInact", "publication_year": 2025, "doi": "10.1000/iso.inact"},
        )

        client = self._new_client()
        client.login(user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        q_titles = _extract_home_titles(client.get("/", params={"q": "T3IsoToken"}, allow_redirects=False).text)
        self.assertIn(pub_a.title, q_titles)
        self.assertIn(pub_pub.title, q_titles)
        self.assertNotIn(pub_b.title, q_titles)
        self.assertNotIn(pub_inact.title, q_titles)

        col_titles = _extract_home_titles(
            client.get("/", params={"collection": str(shared_col.pk)}, allow_redirects=False).text
        )
        self.assertEqual(col_titles, [pub_a.title])

        grp_b_home = client.get("/", params={"group": str(group_b.pk)}, allow_redirects=False)
        self.assertEqual(grp_b_home.status_code, 200)
        self.assertEqual(_extract_home_titles(grp_b_home.text), [])

        pubs_page = client.get("/publications/", allow_redirects=False)
        self.assertEqual(pubs_page.status_code, 200)
        pub_titles = _extract_pub_titles(pubs_page.text)
        self.assertIn(pub_a.title, pub_titles)
        self.assertIn(pub_pub.title, pub_titles)
        self.assertNotIn(pub_b.title, pub_titles)
        self.assertNotIn(pub_inact.title, pub_titles)

        self.assertEqual(
            client.get("/publications/", params={"group": str(group_b.pk)}, allow_redirects=False).status_code,
            404,
        )
        self.assertEqual(
            client.get("/publications/", params={"group": str(inactive_group.pk)}, allow_redirects=False).status_code,
            404,
        )

        for fmt in ("csv", "xlsx", "bib"):
            exp = client.get("/publications/", params={"format": fmt}, allow_redirects=False)
            self.assertEqual(exp.status_code, 200)
            if fmt == "xlsx":
                with zipfile.ZipFile(io.BytesIO(exp.content)) as zf:
                    body_text = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            else:
                body_text = exp.content.decode("utf-8-sig")
            self.assertIn(pub_a.title, body_text)
            self.assertIn(pub_pub.title, body_text)
            self.assertNotIn(pub_b.title, body_text)
            self.assertNotIn("SecretAuthorB", body_text)
            self.assertNotIn("10.1000/iso.b", body_text)
            self.assertNotIn(pub_inact.title, body_text)

            blocked_exp = client.get(
                "/publications/",
                params={"group": str(group_b.pk), "format": fmt},
                allow_redirects=False,
            )
            self.assertEqual(blocked_exp.status_code, 404)

    def test_t3_05_f4_x_f5_folder_soft_delete_blocks_access_and_restore_recovers(self) -> None:
        from django.utils import timezone

        member = SeedFactory.create_user("t3_05_member", must_change_password=False)
        staff = SeedFactory.create_user("t3_05_staff", is_staff=True, must_change_password=False)
        group = SeedFactory.create_group("T3_05 Group", members=[member, staff], managers=[member])

        parent_folder = SeedFactory.create_folder(group, "T3_05_DelParent", created_by=member)
        child_folder = SeedFactory.create_folder(group, "T3_05_DelChild", parent=parent_folder, created_by=member)

        pdf_bytes = make_pdf_bytes("T3_05 Folder Delete PDF")
        mat_pdf, ver_pdf = SeedFactory.create_material_with_version(
            title="T3_05_Subtree_PDF",
            uploaded_by=member,
            groups=[group],
            folder=child_folder,
            file_name="subtree.pdf",
            file_bytes=pdf_bytes,
        )
        mat_bin, _ = SeedFactory.create_material_with_version(
            title="T3_05_Subtree_BIN",
            uploaded_by=member,
            groups=[group],
            folder=parent_folder,
            file_name="rootblob.bin",
            file_bytes=b"\x00\x01\x02\x03ROOT_BIN",
        )
        # Pre-deleted material inside parent_folder must remain deleted after folder restore
        mat_pre_del, _ = SeedFactory.create_material_with_version(
            title="T3_05_PreDeleted",
            uploaded_by=member,
            groups=[group],
            folder=parent_folder,
            file_name="pre_deleted.txt",
            file_bytes=make_text_bytes("already deleted"),
        )
        mat_pre_del.deleted_at = timezone.now()
        mat_pre_del.deleted_by = member
        mat_pre_del.save(update_fields=["deleted_at", "deleted_by"])

        member_client = self._new_client()
        staff_client = self._new_client()
        member_client.login(member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # Baseline before soft-delete
        home_before = _extract_home_titles(member_client.get("/", allow_redirects=False).text)
        self.assertIn(mat_pdf.title, home_before)
        self.assertIn(mat_bin.title, home_before)
        self.assertNotIn(mat_pre_del.title, home_before)
        for suffix in ("", "download/", "preview/", "preview/content/"):
            self.assertEqual(
                member_client.get(f"/materials/{mat_pdf.pk}/{suffix}", allow_redirects=False).status_code,
                200,
            )

        # Soft-delete parent_folder
        self.assertEqual(
            member_client.get(
                f"/projects/{group.pk}/folders/{parent_folder.pk}/delete/", allow_redirects=False
            ).status_code,
            200,
        )
        del_resp = member_client.post(
            f"/projects/{group.pk}/folders/{parent_folder.pk}/delete/",
            data={},
            allow_redirects=False,
        )
        self.assertEqual(del_resp.status_code, 302)
        self.assertEqual(del_resp.headers.get("Location"), f"/projects/{group.pk}/files/")

        parent_folder.refresh_from_db()
        child_folder.refresh_from_db()
        mat_pdf.refresh_from_db()
        mat_bin.refresh_from_db()
        mat_pre_del.refresh_from_db()
        self.assertIsNotNone(parent_folder.deleted_at)
        self.assertIsNotNone(child_folder.deleted_at)
        self.assertEqual(parent_folder.deletion_batch, child_folder.deletion_batch)
        self.assertEqual(mat_pdf.folder_deletion_batch, parent_folder.deletion_batch)
        self.assertEqual(mat_bin.folder_deletion_batch, parent_folder.deletion_batch)
        self.assertIsNone(mat_pre_del.folder_deletion_batch)

        blob_path = Path(self.server.media_root) / ver_pdf.stored_file.file.name
        self.assertTrue(blob_path.is_file())

        # Hidden and blocked while folder is deleted
        self.assertEqual(
            _extract_home_titles(member_client.get("/", params={"q": "T3_05_Subtree"}).text),
            [],
        )
        folder_filter_home = member_client.get("/", params={"folder": str(parent_folder.pk)})
        self.assertEqual(folder_filter_home.status_code, 200)
        self.assertIn("请重新选择", folder_filter_home.text)
        self.assertEqual(_extract_home_titles(folder_filter_home.text), [])

        for blocked_path in (
            f"/projects/{group.pk}/files/{parent_folder.pk}/",
            f"/projects/{group.pk}/files/{child_folder.pk}/",
            f"/folders/{parent_folder.pk}/download/",
            f"/materials/{mat_pdf.pk}/",
            f"/materials/{mat_pdf.pk}/download/",
            f"/materials/{mat_pdf.pk}/preview/",
            f"/materials/{mat_pdf.pk}/preview/content/",
            f"/materials/{mat_bin.pk}/",
            f"/materials/{mat_bin.pk}/download/",
            f"/materials/{mat_bin.pk}/preview/",
            f"/materials/{mat_bin.pk}/preview/content/",
        ):
            self.assertEqual(
                member_client.get(blocked_path, allow_redirects=False).status_code,
                404,
                f"Expected 404 on {blocked_path}",
            )

        # Recycle bin guards: child folder & individual material restore blocked
        rb = staff_client.get("/recycle-bin/", allow_redirects=False)
        self.assertEqual(rb.status_code, 200)
        self.assertIn("T3_05_DelParent", rb.text)
        self.assertIn("请先恢复所属文件夹", rb.text)

        child_restore = staff_client.get(f"/folders/{child_folder.pk}/restore/", allow_redirects=False)
        self.assertEqual(child_restore.status_code, 302)
        self.assertEqual(child_restore.headers.get("Location"), "/recycle-bin/")

        mat_restore = staff_client.post(
            f"/materials/{mat_pdf.pk}/restore/",
            data={},
            allow_redirects=False,
            csrf_from="/recycle-bin/",
        )
        self.assertEqual(mat_restore.status_code, 302)
        self.assertEqual(mat_restore.headers.get("Location"), "/recycle-bin/")
        self.assertIn("请先从回收站恢复所属文件夹。", staff_client.get("/recycle-bin/").text)
        mat_pdf.refresh_from_db()
        self.assertIsNotNone(mat_pdf.deleted_at)

        # Staff restores parent_folder -> recovers subtree & batch materials, leaves pre-deleted alone
        self.assertEqual(
            staff_client.get(f"/folders/{parent_folder.pk}/restore/", allow_redirects=False).status_code,
            200,
        )
        rest_ok = staff_client.post(
            f"/folders/{parent_folder.pk}/restore/",
            data={"name": "T3_05_DelParent", "parent": ""},
            allow_redirects=False,
        )
        self.assertEqual(rest_ok.status_code, 302)
        self.assertEqual(rest_ok.headers.get("Location"), f"/projects/{group.pk}/files/{parent_folder.pk}/")

        parent_folder.refresh_from_db()
        child_folder.refresh_from_db()
        mat_pdf.refresh_from_db()
        mat_bin.refresh_from_db()
        mat_pre_del.refresh_from_db()
        self.assertIsNone(parent_folder.deleted_at)
        self.assertIsNone(child_folder.deleted_at)
        self.assertIsNone(mat_pdf.deleted_at)
        self.assertIsNone(mat_bin.deleted_at)
        self.assertIsNotNone(mat_pre_del.deleted_at)

        home_after = _extract_home_titles(member_client.get("/", allow_redirects=False).text)
        self.assertIn(mat_pdf.title, home_after)
        self.assertIn(mat_bin.title, home_after)
        self.assertNotIn(mat_pre_del.title, home_after)

        self.assertEqual(
            member_client.get(f"/projects/{group.pk}/files/{child_folder.pk}/", allow_redirects=False).status_code,
            200,
        )
        self.assertEqual(member_client.get(f"/materials/{mat_pdf.pk}/preview/", allow_redirects=False).status_code, 200)
        pdf_preview = member_client.get(f"/materials/{mat_pdf.pk}/preview/content/", allow_redirects=False)
        self.assertEqual(pdf_preview.status_code, 200)
        self.assertEqual(pdf_preview.headers.get("Content-Type"), "application/pdf")
        dl_after = member_client.get(f"/materials/{mat_pdf.pk}/download/", allow_redirects=False)
        self.assertEqual(dl_after.status_code, 200)
        self.assertEqual(dl_after.content, pdf_bytes)

        # Unpreviewable BIN preview returns normal 302 redirect to detail (not 404)
        bin_preview = member_client.get(f"/materials/{mat_bin.pk}/preview/", allow_redirects=False)
        self.assertEqual(bin_preview.status_code, 302)
        self.assertEqual(bin_preview.headers.get("Location"), f"/materials/{mat_bin.pk}/")

        zip_after = member_client.get(f"/folders/{parent_folder.pk}/download/", allow_redirects=False)
        self.assertEqual(zip_after.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(zip_after.content)) as zf:
            self.assertIn("T3_05_DelParent/T3_05_DelChild/subtree.pdf", zf.namelist())
            self.assertIn("T3_05_DelParent/rootblob.bin", zf.namelist())
            self.assertNotIn("T3_05_DelParent/pre_deleted.txt", zf.namelist())

    def test_t3_06_f4_x_f6_cross_project_material_and_folder_move_replaces_groups_clears_collections(
        self,
    ) -> None:
        from library.models import AuditLog

        staff = SeedFactory.create_user("t3_06_staff", is_staff=True, must_change_password=False)
        dual_mgr = SeedFactory.create_user("t3_06_dual_mgr", must_change_password=False)
        single_mgr_a = SeedFactory.create_user("t3_06_single_mgr_a", must_change_password=False)
        member_a = SeedFactory.create_user("t3_06_member_a", must_change_password=False)
        member_shared = SeedFactory.create_user("t3_06_member_shared", must_change_password=False)
        member_b = SeedFactory.create_user("t3_06_member_b", must_change_password=False)

        grp_a = SeedFactory.create_group(
            "T3_06 Group A", members=[member_a, dual_mgr, single_mgr_a], managers=[dual_mgr, single_mgr_a]
        )
        grp_shared = SeedFactory.create_group(
            "T3_06 Group Shared", members=[member_shared, dual_mgr, single_mgr_a], managers=[dual_mgr, single_mgr_a]
        )
        grp_b = SeedFactory.create_group(
            "T3_06 Group B", members=[member_b, dual_mgr, single_mgr_a], managers=[dual_mgr]
        )

        fld_src = SeedFactory.create_folder(grp_a, "T3_06_Src", created_by=dual_mgr)
        fld_subtree = SeedFactory.create_folder(grp_a, "T3_06_Subtree", created_by=dual_mgr)
        fld_dst = SeedFactory.create_folder(grp_b, "T3_06_Dst", created_by=dual_mgr)
        col_a = SeedFactory.create_collection("T3_06 Col A", groups=[grp_a], created_by=dual_mgr)

        mat_direct, _ = SeedFactory.create_material_with_version(
            title="T3_06 Direct Cross Mat",
            uploaded_by=dual_mgr,
            groups=[grp_a, grp_shared],
            folder=fld_src,
            collections=[col_a],
            file_name="direct.pdf",
            file_bytes=make_pdf_bytes("direct cross"),
        )
        mat_sub, _ = SeedFactory.create_material_with_version(
            title="T3_06 Subtree Cross Mat",
            uploaded_by=dual_mgr,
            groups=[grp_a, grp_shared],
            folder=fld_subtree,
            collections=[col_a],
            file_name="sub.pdf",
            file_bytes=make_pdf_bytes("subtree cross"),
        )

        mgr_client = self._new_client()
        staff_client = self._new_client()
        a_client = self._new_client()
        shared_client = self._new_client()
        b_client = self._new_client()

        mgr_client.login(single_mgr_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # Single-group manager (not manager of target grp_b) blocked from cross-project move
        self.assertIn(
            "跨项目移动需要同时具备源项目与目标项目负责人权限，或由系统管理员操作。",
            mgr_client.post(
                "/materials/move/",
                data={
                    "materials": [str(mat_direct.pk)],
                    "folder": str(fld_dst.pk),
                    "confirmed": "yes",
                    "authorization_confirmed": "yes",
                },
                csrf_from=f"/projects/{grp_a.pk}/files/{fld_src.pk}/",
            ).text,
        )
        self.assertIn(
            "跨项目移动需要管理员或双方项目负责人明确确认授权变化。",
            mgr_client.post(
                f"/projects/{grp_a.pk}/folders/{fld_subtree.pk}/move/",
                data={
                    "name": fld_subtree.name,
                    "parent": str(fld_dst.pk),
                    "authorization_confirmed": "yes",
                },
            ).text,
        )

        # Staff without authorization_confirmed="yes" blocked
        self.assertIn(
            "跨项目移动将调整项目授权边界，请明确确认后再操作。",
            staff_client.post(
                "/materials/move/",
                data={"materials": [str(mat_direct.pk)], "folder": str(fld_dst.pk), "confirmed": "yes"},
                csrf_from=f"/projects/{grp_a.pk}/files/{fld_src.pk}/",
            ).text,
        )
        self.assertIn(
            "跨项目移动需要管理员或双方项目负责人明确确认授权变化。",
            staff_client.post(
                f"/projects/{grp_a.pk}/folders/{fld_subtree.pk}/move/",
                data={"name": fld_subtree.name, "parent": str(fld_dst.pk)},
            ).text,
        )

        # Staff with authorization_confirmed="yes" succeeds
        ok_mat = staff_client.post(
            "/materials/move/",
            data={
                "materials": [str(mat_direct.pk)],
                "folder": str(fld_dst.pk),
                "confirmed": "yes",
                "authorization_confirmed": "yes",
            },
            allow_redirects=False,
        )
        self.assertEqual(ok_mat.status_code, 302)
        self.assertEqual(ok_mat.headers.get("Location"), f"/projects/{grp_b.pk}/files/{fld_dst.pk}/")

        ok_fld = staff_client.post(
            f"/projects/{grp_a.pk}/folders/{fld_subtree.pk}/move/",
            data={
                "name": fld_subtree.name,
                "parent": str(fld_dst.pk),
                "authorization_confirmed": "yes",
            },
            allow_redirects=False,
        )
        self.assertEqual(ok_fld.status_code, 302)
        self.assertEqual(ok_fld.headers.get("Location"), f"/projects/{grp_b.pk}/files/{fld_subtree.pk}/")

        mat_direct.refresh_from_db()
        mat_sub.refresh_from_db()
        fld_subtree.refresh_from_db()
        self.assertEqual(fld_subtree.group_id, grp_b.pk)
        self.assertEqual(list(mat_direct.groups.values_list("pk", flat=True)), [grp_b.pk])
        self.assertEqual(list(mat_sub.groups.values_list("pk", flat=True)), [grp_b.pk])
        self.assertEqual(mat_direct.collections.count(), 0)
        self.assertEqual(mat_sub.collections.count(), 0)
        self.assertTrue(
            AuditLog.objects.filter(action="material.cross_group_move", object_id=str(mat_direct.pk)).exists()
        )
        self.assertTrue(AuditLog.objects.filter(action="folder.move", object_id=str(fld_subtree.pk)).exists())

        # Old-group and former extra-group members lose access (404); new-group member gains access (200)
        a_client.login(member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        shared_client.login(member_shared.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        b_client.login(member_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        for old_client in (a_client, shared_client):
            for mat in (mat_direct, mat_sub):
                for suffix in ("", "download/", "preview/", "preview/content/"):
                    self.assertEqual(
                        old_client.get(f"/materials/{mat.pk}/{suffix}", allow_redirects=False).status_code,
                        404,
                    )
            self.assertEqual(
                old_client.get(f"/projects/{grp_a.pk}/files/{fld_subtree.pk}/", allow_redirects=False).status_code,
                404,
            )

        for mat in (mat_direct, mat_sub):
            self.assertEqual(b_client.get(f"/materials/{mat.pk}/", allow_redirects=False).status_code, 200)
            self.assertEqual(b_client.get(f"/materials/{mat.pk}/download/", allow_redirects=False).status_code, 200)
        self.assertEqual(
            b_client.get(f"/projects/{grp_b.pk}/files/{fld_subtree.pk}/", allow_redirects=False).status_code,
            200,
        )

    def test_t3_07_f5_x_f3_record_type_toggle_edit_replace_restore_search_and_version_preview_headers(
        self,
    ) -> None:
        from library.models import AuditLog, Material, PublicationMetadata

        owner = SeedFactory.create_user("t3_07_owner", must_change_password=False)
        group = SeedFactory.create_group("T3_07 Group", members=[owner], managers=[owner])
        cat = SeedFactory.create_category("T3_07 Cat", is_active=True)
        journal = SeedFactory.create_journal("T3_07 Journal", abbreviation="T307J", is_active=True)

        v1_pdf = make_pdf_bytes("V1AlphaBodyToken")
        mat, v1 = SeedFactory.create_material_with_version(
            title="T3_07 Initial Pub",
            uploaded_by=owner,
            groups=[group],
            category=cat,
            record_type="publication",
            file_name="t3_07_v1.pdf",
            file_bytes=v1_pdf,
            extracted_text="V1AlphaBodyToken",
            pub_kwargs={
                "authors": "T307Author",
                "publication_year": 2024,
                "journal": journal,
                "journal_name": journal.name,
                "volume": "3",
                "issue": "1",
                "doi": "10.1000/t307.2024",
            },
        )
        # Seed a companion undated material to verify -document_date nulls_last after toggle
        mat_null, _ = SeedFactory.create_material_with_version(
            title="T3_07 Undated Material",
            uploaded_by=owner,
            groups=[group],
            record_type="material",
            file_name="undated.txt",
            file_bytes=make_text_bytes("undated"),
            document_date=None,
        )

        # Deactivate taxonomy to also assert BE-03 preservation across edits
        cat.is_active = False
        cat.save(update_fields=["is_active"])
        journal.is_active = False
        journal.save(update_fields=["is_active"])

        client = self._new_client()
        client.login(owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # 1) Toggle publication -> material with document_date; PublicationMetadata preserved
        to_mat = client.post(
            f"/materials/{mat.pk}/edit/",
            data={
                "record_type": "material",
                "title": "T3_07 As Material",
                "description": "Toggled to material",
                "category": str(cat.pk),
                "tags": "t307tag",
                "document_date": "2024-06-15",
                "groups": [str(group.pk)],
            },
            allow_redirects=False,
            csrf_from=f"/materials/{mat.pk}/edit/",
        )
        self.assertEqual(to_mat.status_code, 302)
        mat.refresh_from_db()
        self.assertEqual(mat.record_type, Material.RecordType.MATERIAL)
        self.assertEqual(mat.document_date, date(2024, 6, 15))
        self.assertEqual(mat.category_id, cat.pk)
        pub_meta = PublicationMetadata.objects.get(material=mat)
        self.assertEqual(pub_meta.journal_id, journal.pk)
        self.assertEqual(pub_meta.doi, "10.1000/t307.2024")

        # While record_type == material, publication filters & /publications/ & exports exclude it
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"group": str(group.pk), "record_type": "publication"}).text),
            [],
        )
        self.assertEqual(_extract_home_titles(client.get("/", params={"author": "T307Author"}).text), [])
        self.assertEqual(
            _extract_pub_titles(client.get("/publications/", params={"group": str(group.pk)}).text),
            [],
        )
        self.assertNotIn(
            "T3_07 As Material",
            client.get("/publications/", params={"format": "csv"}).content.decode("utf-8-sig"),
        )
        sorted_titles = _extract_home_titles(
            client.get("/", params={"group": str(group.pk), "sort": "-document_date"}).text
        )
        self.assertEqual(sorted_titles.index("T3_07 As Material"), 0)
        self.assertGreater(sorted_titles.index(mat_null.title), sorted_titles.index("T3_07 As Material"))

        # 2) Replace file (v1 -> v2) with unique body token
        v2_pdf = make_pdf_bytes("V2BetaBodyToken")
        rep = client.post_multipart(
            f"/materials/{mat.pk}/replace/",
            files={"file": ("t3_07_v2.pdf", v2_pdf, "application/pdf")},
            allow_redirects=False,
            csrf_from=f"/materials/{mat.pk}/",
        )
        self.assertEqual(rep.status_code, 302)
        mat.refresh_from_db()
        v2 = mat.current_version
        self.assertEqual(v2.version_number, 2)

        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "V2BetaBodyToken"}).text),
            ["T3_07 As Material"],
        )
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "V1AlphaBodyToken"}).text),
            [],
        )

        # 3) Positive-path historical version preview & headers on v1
        vp_page = client.get(f"/materials/{mat.pk}/versions/{v1.pk}/preview/", allow_redirects=False)
        self.assertEqual(vp_page.status_code, 200)
        self.assertIn("no-store", vp_page.headers.get("Cache-Control", "").lower())
        self.assertIn("v1", vp_page.text)
        self.assertIn("<iframe", vp_page.text)
        self.assertIn(f"/materials/{mat.pk}/versions/{v1.pk}/preview/content/", vp_page.text)
        self.assertIn(f"/materials/{mat.pk}/versions/{v1.pk}/download/", vp_page.text)

        vp_content = client.get(f"/materials/{mat.pk}/versions/{v1.pk}/preview/content/", allow_redirects=False)
        self.assertEqual(vp_content.status_code, 200)
        self.assertEqual(vp_content.headers.get("Content-Type"), "application/pdf")
        self.assertTrue(vp_content.headers.get("Content-Disposition", "").startswith("inline"))
        self.assertEqual(vp_content.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(vp_content.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(vp_content.headers.get("Cache-Control"), "private, no-store")
        self.assertIn("frame-ancestors 'self'", vp_content.headers.get("Content-Security-Policy", ""))
        self.assertEqual(vp_content.content, v1_pdf)
        self.assertTrue(
            AuditLog.objects.filter(action="material.preview", object_id=str(mat.pk), details={"version": 1}).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="material.preview.content", object_id=str(mat.pk), details={"version": 1}
            ).exists()
        )

        # 4) Restore v1 as v3 and toggle back to publication
        self.assertEqual(
            client.get(f"/materials/{mat.pk}/versions/{v1.pk}/restore/", allow_redirects=False).status_code,
            200,
        )
        rest_v3 = client.post(
            f"/materials/{mat.pk}/versions/{v1.pk}/restore/",
            data={},
            allow_redirects=False,
        )
        self.assertEqual(rest_v3.status_code, 302)
        mat.refresh_from_db()
        self.assertEqual(mat.current_version.version_number, 3)

        to_pub = client.post(
            f"/materials/{mat.pk}/edit/",
            data={
                "record_type": "publication",
                "title": "T3_07 Restored Publication",
                "description": "Back to publication with v3",
                "category": str(cat.pk),
                "tags": "t307tag",
                "document_date": "2024-06-15",
                "groups": [str(group.pk)],
                "authors": "T307Author",
                "publication_year": "2025",
                "journal": str(journal.pk),
                "journal_name": journal.name,
                "volume": "3",
                "issue": "1",
                "doi": "10.1000/t307.2025",
            },
            allow_redirects=False,
            csrf_from=f"/materials/{mat.pk}/edit/",
        )
        self.assertEqual(to_pub.status_code, 302)
        mat.refresh_from_db()
        self.assertEqual(mat.record_type, Material.RecordType.PUBLICATION)
        self.assertIsNone(mat.document_date)
        self.assertEqual(mat.category_id, cat.pk)
        self.assertEqual(mat.publication.journal_id, journal.pk)

        # Search, /publications/, and exports now match v3 (v1 restored text) and updated publication metadata
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "V1AlphaBodyToken"}).text),
            ["T3_07 Restored Publication"],
        )
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "V2BetaBodyToken"}).text),
            [],
        )
        self.assertEqual(
            _extract_pub_titles(client.get("/publications/", params={"group": str(group.pk), "year": "2025"}).text),
            ["T3_07 Restored Publication"],
        )
        bib_out = client.get("/publications/", params={"group": str(group.pk), "year": "2025", "format": "bib"}).text
        self.assertIn("T3_07 Restored Publication", bib_out)
        self.assertIn("10.1000/t307.2025", bib_out)

    def test_t3_08_f6_x_f7_staff_superuser_isolation_collection_group_removal_manager_and_public_rules(
        self,
    ) -> None:
        from library.models import ArchiveGroup, MaterialCollection, UserAccountState

        superuser = SeedFactory.create_user("t3_08_super", is_superuser=True, must_change_password=False)
        staff = SeedFactory.create_user("t3_08_staff", is_staff=True, must_change_password=False)
        mgr_a = SeedFactory.create_user("t3_08_mgr_a", must_change_password=False)
        clean_member = SeedFactory.create_user("t3_08_clean_member", must_change_password=False)

        pub_group = SeedFactory.seed_public_group("T3_08 Public")
        group_a = SeedFactory.create_group("T3_08 Group A", members=[mgr_a], managers=[mgr_a])
        group_b = SeedFactory.create_group("T3_08 Group B", members=[staff])
        inactive_group = SeedFactory.create_group("T3_08 Inactive Group", is_active=False)

        col_ab = SeedFactory.create_collection("T3_08 Col AB", groups=[group_a, group_b], created_by=staff)
        col_a_only = SeedFactory.create_collection("T3_08 Col A Only", groups=[group_a], created_by=mgr_a)

        staff_client = self._new_client()
        super_client = self._new_client()
        mgr_client = self._new_client()
        member_client = self._new_client()

        staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        super_client.login(superuser.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        mgr_client.login(mgr_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        member_client.login(clean_member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # BE-02: Staff vs superuser isolation
        users_list = staff_client.get("/manage/users/", allow_redirects=False)
        self.assertEqual(users_list.status_code, 200)
        self.assertNotIn(superuser.username, users_list.text)

        for target_path in (
            f"/manage/users/{superuser.pk}/",
            f"/manage/users/{superuser.pk}/reset-password/",
        ):
            self.assertEqual(staff_client.get(target_path, allow_redirects=False).status_code, 404)
            self.assertEqual(
                staff_client.post(target_path, data={}, csrf_from="/manage/users/", allow_redirects=False).status_code,
                404,
            )

        # Staff cannot grant is_staff, assign public/inactive group, self-deactivate, or self-reset
        staff_grant = staff_client.post(
            f"/manage/users/{clean_member.pk}/",
            data={"username": clean_member.username, "is_active": "on", "is_staff": "on"},
            allow_redirects=False,
            csrf_from=f"/manage/users/{clean_member.pk}/",
        )
        self.assertEqual(staff_grant.status_code, 302)
        clean_member.refresh_from_db()
        self.assertFalse(clean_member.is_staff)

        for disallowed_grp in (pub_group, inactive_group):
            bad_assign = staff_client.post(
                f"/manage/users/{clean_member.pk}/",
                data={
                    "username": clean_member.username,
                    "is_active": "on",
                    "archive_groups": [str(disallowed_grp.pk)],
                },
                allow_redirects=False,
                csrf_from=f"/manage/users/{clean_member.pk}/",
            )
            self.assertEqual(bad_assign.status_code, 200)
            self.assertEqual(clean_member.archive_groups.count(), 0)

        self_deact = staff_client.post(
            f"/manage/users/{staff.pk}/",
            data={"username": staff.username},
            allow_redirects=False,
            csrf_from=f"/manage/users/{staff.pk}/",
        )
        self.assertEqual(self_deact.status_code, 200)
        self.assertIn("不能停用当前登录账户。", self_deact.text)
        staff.refresh_from_db()
        self.assertTrue(staff.is_active)

        self_reset = staff_client.post(
            f"/manage/users/{staff.pk}/reset-password/",
            data={},
            allow_redirects=False,
            csrf_from="/manage/users/",
        )
        self.assertEqual(self_reset.status_code, 302)
        self.assertEqual(self_reset.headers.get("Location"), "/account/")
        self.assertFalse(UserAccountState.objects.get(user=staff).must_change_password)

        # Superuser CAN view superuser & grant is_staff
        self.assertIn(superuser.username, super_client.get("/manage/users/").text)
        self.assertEqual(super_client.get(f"/manage/users/{superuser.pk}/", allow_redirects=False).status_code, 200)
        su_grant = super_client.post(
            f"/manage/users/{clean_member.pk}/",
            data={"username": clean_member.username, "is_active": "on", "is_staff": "on"},
            allow_redirects=False,
            csrf_from=f"/manage/users/{clean_member.pk}/",
        )
        self.assertEqual(su_grant.status_code, 302)
        clean_member.refresh_from_db()
        self.assertTrue(clean_member.is_staff)

        # Group Option 1 (managers independent of members) & public group metadata-only edit rules
        opt1_grp = staff_client.post(
            "/manage/groups/",
            data={
                "name": "T3_08 Option1 Manager Group",
                "members": [str(mgr_a.pk)],
                "managers": [str(staff.pk)],
                "is_active": "on",
            },
            allow_redirects=False,
            csrf_from="/manage/groups/",
        )
        self.assertEqual(opt1_grp.status_code, 302)
        created_opt1 = ArchiveGroup.objects.get(name="T3_08 Option1 Manager Group")
        self.assertFalse(created_opt1.members.filter(pk=staff.pk).exists())
        self.assertTrue(created_opt1.managers.filter(pk=staff.pk).exists())

        pub_edit_get = staff_client.get(f"/manage/groups/{pub_group.pk}/", allow_redirects=False)
        self.assertEqual(pub_edit_get.status_code, 200)
        self.assertIn(
            "公共资料组对所有启用成员默认开放，成员关系与启用状态由系统维护；可在此切换“公开组写入策略”或修改名称与说明。",
            pub_edit_get.text,
        )
        self.assertIn('class="manage-form"', pub_edit_get.text)

        pub_edit_post = staff_client.post(
            f"/manage/groups/{pub_group.pk}/",
            data={
                "name": "T3_08 Updated Public",
                "description": "公开区说明",
                "members": [str(mgr_a.pk)],
                "is_active": "",
            },
            allow_redirects=False,
            csrf_from=f"/manage/groups/{pub_group.pk}/",
        )
        self.assertEqual(pub_edit_post.status_code, 302)
        self.assertEqual(pub_edit_post.headers.get("Location"), "/manage/groups/")
        pub_group.refresh_from_db()
        self.assertEqual(pub_group.name, "T3_08 Updated Public")
        self.assertEqual(pub_group.description, "公开区说明")
        self.assertTrue(pub_group.is_public)
        self.assertTrue(pub_group.is_active)
        self.assertEqual(pub_group.members.count(), 0)

        # Collection rules & BE-01 (check before clean_member was promoted, or use another regular user)
        non_mgr_user = SeedFactory.create_user("t3_08_non_mgr_member", must_change_password=False)
        non_mgr_client = self._new_client()
        non_mgr_client.login(non_mgr_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        self.assertEqual(
            non_mgr_client.get(f"/manage/collections/{col_ab.pk}/", allow_redirects=False).status_code,
            404,
        )

        # Non-staff manager_a editing col_ab preserves unmanaged group_b
        mgr_save_ab = mgr_client.post(
            f"/manage/collections/{col_ab.pk}/",
            data={"name": "T3_08 Col AB Mgr", "description": "by mgr", "groups": [str(group_a.pk)]},
            allow_redirects=False,
            csrf_from=f"/manage/collections/{col_ab.pk}/",
        )
        self.assertEqual(mgr_save_ab.status_code, 302)
        self.assertEqual(
            set(col_ab.groups.values_list("pk", flat=True)),
            {group_a.pk, group_b.pk},
        )

        # Non-staff manager cannot clear last group from col_a_only
        mgr_clear = mgr_client.post(
            f"/manage/collections/{col_a_only.pk}/",
            data={"name": "T3_08 Col A Only", "description": "empty"},
            allow_redirects=False,
            csrf_from=f"/manage/collections/{col_a_only.pk}/",
        )
        self.assertEqual(mgr_clear.status_code, 200)
        self.assertIn("集合至少需要关联一个项目/课题组；如需创建仅自己可见的个人阅读清单", mgr_clear.text)
        self.assertEqual(list(col_a_only.groups.values_list("pk", flat=True)), [group_a.pk])

        # BE-01: Staff CAN remove group_b from col_ab
        staff_save_ab = staff_client.post(
            f"/manage/collections/{col_ab.pk}/",
            data={"name": "T3_08 Col AB Staff", "description": "by staff", "groups": [str(group_a.pk)]},
            allow_redirects=False,
            csrf_from=f"/manage/collections/{col_ab.pk}/",
        )
        self.assertEqual(staff_save_ab.status_code, 302)
        col_ab = MaterialCollection.objects.get(pk=col_ab.pk)
        self.assertEqual(list(col_ab.groups.values_list("pk", flat=True)), [group_a.pk])

    def test_t3_09_f2_x_f5_x_f3_corrupt_failed_upload_replace_and_retry_recovery_search_preview(
        self,
    ) -> None:
        from library.models import AuditLog, MaterialVersion, UploadBatch, UploadBatchItem

        owner = SeedFactory.create_user("t3_09_owner", must_change_password=False)
        group = SeedFactory.create_group("T3_09 Group", members=[owner], managers=[owner])

        client = self._new_client()
        client.login(owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # Path A: Corrupt signature upload -> FAILED -> file replace recovery -> search & preview
        up_corrupt = client.upload_files(
            files=[("files", ("corrupt_t309.pdf", b"NOT_A_REAL_PDF_FILE", "application/pdf"))],
            data={"record_type": "material", "groups": [str(group.pk)], "title": "T3_09 Corrupt Upload"},
            allow_redirects=False,
        )
        self.assertEqual(up_corrupt.status_code, 302)
        batch_url = up_corrupt.headers["Location"]
        batch_id = int(re.search(r"/batches/(\d+)/", batch_url).group(1))
        batch_page = client.get(batch_url, allow_redirects=False)
        self.assertEqual(batch_page.status_code, 200)
        self.assertIn("解析失败", batch_page.text)
        self.assertIn("文件解析失败：ValueError", batch_page.text)

        batch_item = UploadBatchItem.objects.get(batch_id=batch_id)
        mat_a = batch_item.material
        self.assertEqual(batch_item.status, MaterialVersion.Status.FAILED)
        self.assertEqual(mat_a.current_version.status, MaterialVersion.Status.FAILED)

        prev_redir = client.get(f"/materials/{mat_a.pk}/preview/", allow_redirects=False)
        self.assertEqual(prev_redir.status_code, 302)
        self.assertEqual(prev_redir.headers.get("Location"), f"/materials/{mat_a.pk}/")
        self.assertEqual(
            client.get(f"/materials/{mat_a.pk}/preview/content/", allow_redirects=False).status_code,
            404,
        )
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "T309ReplaceRecoveredToken"}).text),
            [],
        )

        # Recover via replace_material
        valid_pdf = make_pdf_bytes("T309ReplaceRecoveredToken")
        rep = client.post_multipart(
            f"/materials/{mat_a.pk}/replace/",
            files={"file": ("recovered_t309.pdf", valid_pdf, "application/pdf")},
            allow_redirects=False,
            csrf_from=f"/materials/{mat_a.pk}/",
        )
        self.assertEqual(rep.status_code, 302)
        mat_a.refresh_from_db()
        batch_item.refresh_from_db()
        self.assertEqual(mat_a.current_version.status, MaterialVersion.Status.READY)
        self.assertEqual(batch_item.status, MaterialVersion.Status.READY)
        self.assertIn("已完成", client.get(batch_url).text)
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "T309ReplaceRecoveredToken"}).text),
            ["T3_09 Corrupt Upload"],
        )
        self.assertEqual(client.get(f"/materials/{mat_a.pk}/preview/", allow_redirects=False).status_code, 200)
        pc_a = client.get(f"/materials/{mat_a.pk}/preview/content/", allow_redirects=False)
        self.assertEqual(pc_a.status_code, 200)
        self.assertEqual(pc_a.headers.get("Content-Type"), "application/pdf")
        self.assertEqual(pc_a.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(pc_a.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(pc_a.headers.get("Cache-Control"), "private, no-store")
        self.assertIn("frame-ancestors 'self'", pc_a.headers.get("Content-Security-Policy", ""))

        # Path B: FAILED .docx + UploadBatchItem -> retry_processing recovery (LibreOffice + search + preview)
        mat_b, ver_b = SeedFactory.create_material_with_version(
            title="T3_09 Retry Docx",
            uploaded_by=owner,
            groups=[group],
            file_name="retry_t309.docx",
            file_bytes=make_docx_bytes(("T309RetryDocxToken",)),
            status=MaterialVersion.Status.FAILED,
        )
        ver_b.error_message = "模拟工作进程异常"
        ver_b.save(update_fields=["error_message"])
        retry_batch = UploadBatch.objects.create(created_by=owner, title="T3_09 Retry Batch")
        retry_item = UploadBatchItem.objects.create(
            batch=retry_batch,
            material=mat_b,
            original_name="retry_t309.docx",
            status=MaterialVersion.Status.FAILED,
            error_message="模拟工作进程异常",
        )

        self.assertEqual(client.get(f"/materials/{mat_b.pk}/preview/", allow_redirects=False).status_code, 302)
        self.assertEqual(
            client.get(f"/materials/{mat_b.pk}/preview/content/", allow_redirects=False).status_code,
            404,
        )
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "T309RetryDocxToken"}).text),
            [],
        )
        self.assertIn("解析失败", client.get(f"/batches/{retry_batch.pk}/").text)

        retry_resp = client.post(
            f"/materials/{mat_b.pk}/versions/{ver_b.pk}/retry/",
            data={},
            allow_redirects=False,
            csrf_from=f"/materials/{mat_b.pk}/",
        )
        self.assertEqual(retry_resp.status_code, 302)
        self.assertEqual(retry_resp.headers.get("Location"), f"/materials/{mat_b.pk}/")

        ver_b.refresh_from_db()
        retry_item.refresh_from_db()
        self.assertEqual(ver_b.status, MaterialVersion.Status.READY)
        self.assertEqual(ver_b.error_message, "")
        self.assertTrue(bool(ver_b.preview_file))
        self.assertEqual(retry_item.status, MaterialVersion.Status.READY)
        self.assertTrue(
            AuditLog.objects.filter(actor=owner, action="material.processing.retry", object_id=str(mat_b.pk)).exists()
        )
        self.assertIn("已完成", client.get(f"/batches/{retry_batch.pk}/").text)
        self.assertEqual(
            _extract_home_titles(client.get("/", params={"q": "T309RetryDocxToken"}).text),
            ["T3_09 Retry Docx"],
        )

        prev_b = client.get(f"/materials/{mat_b.pk}/preview/", allow_redirects=False)
        self.assertEqual(prev_b.status_code, 200)
        self.assertIn("<iframe", prev_b.text)
        pc_b = client.get(f"/materials/{mat_b.pk}/preview/content/", allow_redirects=False)
        self.assertEqual(pc_b.status_code, 200)
        self.assertEqual(pc_b.headers.get("Content-Type"), "application/pdf")
        self.assertTrue(pc_b.content.startswith(b"%PDF-"))
        self.assertEqual(pc_b.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(pc_b.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(pc_b.headers.get("Cache-Control"), "private, no-store")
        self.assertIn("frame-ancestors 'self'", pc_b.headers.get("Content-Security-Policy", ""))

    def test_t3_10_f1_x_f7_x_f6_admin_create_user_forced_change_cjk_profile_and_group_upload(self) -> None:
        from django.contrib.auth import get_user_model

        from library.models import AuditLog, Material, UserAccountState

        user_model = get_user_model()
        staff = SeedFactory.create_user("t3_10_staff", is_staff=True, must_change_password=False)
        group_a = SeedFactory.create_group("T3_10 Group A")
        group_b = SeedFactory.create_group("T3_10 Group B")
        mat_b, _ = SeedFactory.create_material_with_version(
            title="T3_10 Secret B",
            uploaded_by=staff,
            groups=[group_b],
            file_name="secret_b.pdf",
            file_bytes=make_pdf_bytes("Secret B"),
        )

        staff_client = self._new_client()
        new_client = self._new_client()
        staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        create_resp = staff_client.post(
            "/manage/users/",
            data={"username": "t3_10_sima", "archive_groups": [str(group_a.pk)]},
            allow_redirects=False,
            csrf_from="/manage/users/",
        )
        self.assertEqual(create_resp.status_code, 200)
        self.assertIn("no-store", create_resp.headers.get("Cache-Control", "").lower())
        pw_match = re.search(
            r'<textarea id="initial-credentials"[^>]*>.*?初始密码：([^\r\n<]+)',
            create_resp.text,
            re.DOTALL,
        )
        self.assertIsNotNone(pw_match)
        initial_pw = html.unescape(pw_match.group(1).strip())
        self.assertGreaterEqual(len(initial_pw), 24)

        new_user = user_model.objects.get(username="t3_10_sima")
        self.assertTrue(UserAccountState.objects.get(user=new_user).must_change_password)
        audit = AuditLog.objects.get(action="account.create", object_id=str(new_user.pk))
        self.assertNotIn(initial_pw, repr(audit.details))
        self.assertNotIn(initial_pw, staff_client.get("/manage/users/").text)
        self.assertNotIn(initial_pw, staff_client.get(f"/manage/users/{new_user.pk}/").text)

        # First-login forced password change
        login_resp = new_client.login("t3_10_sima", initial_pw, allow_redirects=False)
        self.assertEqual(login_resp.status_code, 302)
        self.assertEqual(login_resp.headers.get("Location"), "/password/change/")

        gate_home = new_client.get("/", allow_redirects=False)
        self.assertEqual(gate_home.status_code, 302)
        self.assertEqual(gate_home.headers.get("Location"), "/password/change/")

        pw_page = new_client.get("/password/change/", allow_redirects=False)
        self.assertEqual(pw_page.status_code, 200)
        self.assertNotIn('class="main-nav"', pw_page.text)

        new_pw = "T3-10-SimaStrong!2026"
        changed = new_client.change_initial_password(initial_pw, new_pw, allow_redirects=False)
        self.assertEqual(changed.status_code, 302)
        self.assertEqual(changed.headers.get("Location"), "/")
        self.assertFalse(UserAccountState.objects.get(user=new_user).must_change_password)
        self.assertTrue(AuditLog.objects.filter(actor=new_user, action="account.initial_password.changed").exists())

        # Update profile with CJK last_name + first_name -> 司马迁
        prof_resp = new_client.post(
            "/account/",
            data={
                "section": "profile",
                "last_name": "司马",
                "first_name": "迁",
                "email": "sima@example.org",
            },
            allow_redirects=False,
            csrf_from="/account/",
        )
        self.assertEqual(prof_resp.status_code, 302)
        self.assertEqual(prof_resp.headers.get("Location"), "/account/")

        # Upload material to Group A
        up_resp = new_client.upload_files(
            files=[("files", ("shiji.pdf", make_pdf_bytes("Shiji PDF Token"), "application/pdf"))],
            data={
                "record_type": "material",
                "groups": [str(group_a.pk)],
                "title": "T3_10 史记研究笔记",
            },
            allow_redirects=False,
        )
        self.assertEqual(up_resp.status_code, 302)
        mat_a = Material.objects.get(title="T3_10 史记研究笔记")

        home_resp = new_client.get("/", params={"q": "史记研究笔记"}, allow_redirects=False)
        self.assertEqual(home_resp.status_code, 200)
        self.assertIn("司马迁", home_resp.text)
        self.assertNotIn("迁 司马", home_resp.text)
        self.assertIn("T3_10 史记研究笔记", home_resp.text)

        detail_resp = new_client.get(f"/materials/{mat_a.pk}/", allow_redirects=False)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertIn("司马迁", detail_resp.text)
        self.assertNotIn("迁 司马", detail_resp.text)

        # Group B remains strictly isolated (404)
        for path in (
            f"/projects/{group_b.pk}/",
            f"/materials/{mat_b.pk}/",
            f"/materials/{mat_b.pk}/download/",
        ):
            self.assertEqual(new_client.get(path, allow_redirects=False).status_code, 404)

    def test_t3_11_f4_x_f6_group_manager_vs_regular_member_permissions(self) -> None:
        from library.models import Folder, MaterialCollection

        manager_a = SeedFactory.create_user("t3_11_mgr_a", must_change_password=False)
        member_a = SeedFactory.create_user("t3_11_member_a", must_change_password=False)
        peer_a = SeedFactory.create_user("t3_11_peer_a", must_change_password=False)

        group_a = SeedFactory.create_group(
            "T3_11 Group A",
            members=[manager_a, member_a, peer_a],
            managers=[manager_a],
        )
        dst_parent = SeedFactory.create_folder(group_a, "T3_11_Dst", created_by=manager_a)
        folder_peer_empty = SeedFactory.create_folder(group_a, "T3_11_PeerEmpty", created_by=peer_a)
        folder_with_mat = SeedFactory.create_folder(group_a, "T3_11_HasMemberMat", created_by=manager_a)

        mat_member, _ = SeedFactory.create_material_with_version(
            title="T3_11 Member Uploaded Doc",
            uploaded_by=member_a,
            groups=[group_a],
            folder=folder_with_mat,
            file_name="member_doc.pdf",
            file_bytes=make_pdf_bytes("Member owned doc"),
        )

        mgr_client = self._new_client()
        member_client = self._new_client()
        peer_client = self._new_client()
        mgr_client.login(manager_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        member_client.login(member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        peer_client.login(peer_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # 1) Manager CAN create/edit MaterialCollection; regular members cannot create for group_a or edit existing
        member_col_create = member_client.post(
            "/manage/collections/",
            data={"name": "Member Unauthorized Col", "groups": [str(group_a.pk)]},
            allow_redirects=False,
            csrf_from="/manage/collections/",
        )
        self.assertEqual(member_col_create.status_code, 200)
        self.assertFalse(MaterialCollection.objects.filter(name="Member Unauthorized Col").exists())
        col_create = mgr_client.post(
            "/manage/collections/",
            data={"name": "T3_11 Manager Col", "description": "desc", "groups": [str(group_a.pk)]},
            allow_redirects=False,
            csrf_from="/manage/collections/",
        )
        self.assertEqual(col_create.status_code, 302)
        col = MaterialCollection.objects.get(name="T3_11 Manager Col")
        self.assertEqual(
            member_client.get(f"/manage/collections/{col.pk}/", allow_redirects=False).status_code,
            404,
        )
        self.assertEqual(
            peer_client.get(f"/manage/collections/{col.pk}/", allow_redirects=False).status_code,
            404,
        )
        col_edit = mgr_client.post(
            f"/manage/collections/{col.pk}/",
            data={"name": "T3_11 Manager Col Edited", "description": "desc2", "groups": [str(group_a.pk)]},
            allow_redirects=False,
            csrf_from=f"/manage/collections/{col.pk}/",
        )
        self.assertEqual(col_edit.status_code, 302)
        col.refresh_from_db()
        self.assertEqual(col.name, "T3_11 Manager Col Edited")

        # 2) Non-creator regular member (member_a) CANNOT rename/move/delete peer_a's empty folder (404),
        #    while group manager (manager_a) CAN rename, move, and delete it
        for op in ("rename", "move", "delete"):
            self.assertEqual(
                member_client.get(
                    f"/projects/{group_a.pk}/folders/{folder_peer_empty.pk}/{op}/",
                    allow_redirects=False,
                ).status_code,
                404,
            )

        self.assertEqual(
            mgr_client.post(
                f"/projects/{group_a.pk}/folders/{folder_peer_empty.pk}/rename/",
                data={"name": "T3_11_PeerRenamed", "description": ""},
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/{folder_peer_empty.pk}/",
            ).status_code,
            302,
        )
        self.assertEqual(
            mgr_client.post(
                f"/projects/{group_a.pk}/folders/{folder_peer_empty.pk}/move/",
                data={"name": "T3_11_PeerRenamed", "parent": str(dst_parent.pk)},
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/{folder_peer_empty.pk}/",
            ).status_code,
            302,
        )
        self.assertEqual(
            mgr_client.post(
                f"/projects/{group_a.pk}/folders/{folder_peer_empty.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/{folder_peer_empty.pk}/",
            ).status_code,
            302,
        )
        folder_peer_empty.refresh_from_db()
        self.assertIsNotNone(folder_peer_empty.deleted_at)
        self.assertEqual(folder_peer_empty.parent_id, dst_parent.pk)

        # 3) Manager CAN manage/move/delete/restore same-group member material and its folder,
        #    AND IS BLOCKED when a material spans an unmanaged private group (group_b)
        group_b = SeedFactory.create_group("T3_11 Group B", members=[member_a])
        mat_member.refresh_from_db()
        self.assertEqual(
            mgr_client.get(f"/materials/{mat_member.pk}/edit/", allow_redirects=False).status_code,
            200,
        )
        self.assertEqual(
            mgr_client.post(
                f"/projects/{group_a.pk}/folders/{folder_with_mat.pk}/move/",
                data={"name": folder_with_mat.name, "parent": str(dst_parent.pk)},
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/{folder_with_mat.pk}/",
            ).status_code,
            302,
        )
        self.assertEqual(
            mgr_client.post(
                f"/projects/{group_a.pk}/folders/{folder_with_mat.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/{folder_with_mat.pk}/",
            ).status_code,
            302,
        )
        folder_with_mat.refresh_from_db()
        self.assertIsNotNone(folder_with_mat.deleted_at)
        self.assertEqual(
            mgr_client.post(
                f"/folders/{folder_with_mat.pk}/restore/",
                data={},
                allow_redirects=False,
                csrf_from="/recycle-bin/",
            ).status_code,
            302,
        )
        folder_with_mat.refresh_from_db()
        self.assertIsNone(folder_with_mat.deleted_at)

        # Now attach group_b (unmanaged by manager_a) to mat_member -> blocked across all ops
        mat_member.groups.add(group_b)
        for op, payload in (
            ("move", {"name": folder_with_mat.name, "parent": ""}),
            ("delete", {}),
        ):
            blocked_get = mgr_client.get(
                f"/projects/{group_a.pk}/folders/{folder_with_mat.pk}/{op}/",
                allow_redirects=False,
            )
            self.assertEqual(blocked_get.status_code, 302)
            self.assertEqual(
                blocked_get.headers.get("Location"),
                f"/projects/{group_a.pk}/files/{folder_with_mat.pk}/",
            )
            browse_page = mgr_client.get(blocked_get.headers["Location"])
            self.assertIn("此目录包含跨其他分组共享或你无权管理的资料，请联系系统管理员处理。", browse_page.text)

            blocked_post = mgr_client.post(
                f"/projects/{group_a.pk}/folders/{folder_with_mat.pk}/{op}/",
                data=payload,
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/{folder_with_mat.pk}/",
            )
            self.assertEqual(blocked_post.status_code, 302)

        self.assertEqual(
            mgr_client.post(
                "/folders/batch/",
                data={"folders": [str(folder_with_mat.pk)], "operation": "delete"},
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/",
            ).status_code,
            404,
        )
        folder_with_mat.refresh_from_db()
        self.assertIsNone(folder_with_mat.deleted_at)

        # 4) Manager (non-uploader) is BLOCKED from editing/replacing/deleting cross-unmanaged-group member's material
        edit_blocked = mgr_client.get(f"/materials/{mat_member.pk}/edit/", allow_redirects=False)
        self.assertEqual(edit_blocked.status_code, 302)
        self.assertEqual(edit_blocked.headers.get("Location"), f"/materials/{mat_member.pk}/")
        self.assertIn(
            "只有上传者、分组编辑者或管理员可以编辑该资料。", mgr_client.get(edit_blocked.headers["Location"]).text
        )

        rep_blocked = mgr_client.post_multipart(
            f"/materials/{mat_member.pk}/replace/",
            files={"file": ("hijack.pdf", make_pdf_bytes("hijack"), "application/pdf")},
            allow_redirects=False,
            csrf_from=f"/materials/{mat_member.pk}/",
        )
        self.assertEqual(rep_blocked.status_code, 302)
        self.assertEqual(mat_member.versions.count(), 1)

        del_blocked = mgr_client.post(
            f"/materials/{mat_member.pk}/delete/",
            data={},
            allow_redirects=False,
            csrf_from=f"/materials/{mat_member.pk}/",
        )
        self.assertEqual(del_blocked.status_code, 302)
        self.assertEqual(del_blocked.headers.get("Location"), "/")
        mat_member.refresh_from_db()
        self.assertIsNone(mat_member.deleted_at)
        self.assertEqual(
            mgr_client.post(
                "/materials/move/",
                data={"materials": [str(mat_member.pk)]},
                allow_redirects=False,
                csrf_from=f"/projects/{group_a.pk}/files/{folder_with_mat.pk}/",
            ).status_code,
            404,
        )
        self.assertEqual(
            mgr_client.post(
                f"/materials/{mat_member.pk}/versions/{mat_member.current_version_id}/retry/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_member.pk}/",
            ).status_code,
            404,
        )
        self.assertTrue(Folder.objects.filter(pk=folder_with_mat.pk, deleted_at__isnull=True).exists())


if __name__ == "__main__":
    unittest.main()
