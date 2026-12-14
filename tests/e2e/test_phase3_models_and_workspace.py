"""Opaque-box E2E tests for Phase 3 F2, F3, F5, and F6 (Models, Collaboration, Workspace, Saved Filters)."""

from __future__ import annotations

from html.parser import HTMLParser
import time
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()


class _MainNavParser(HTMLParser):
    """Extract links and `aria-current="page"` counts inside `<nav class="main-nav">`."""

    def __init__(self) -> None:
        super().__init__()
        self._nav_depth = 0
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "nav":
            classes = attr_map.get("class", "").split()
            if self._nav_depth > 0 or "main-nav" in classes:
                self._nav_depth += 1
        elif self._nav_depth > 0 and tag.lower() == "a":
            self.links.append(
                {
                    "href": attr_map.get("href", ""),
                    "aria_current": attr_map.get("aria-current", ""),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "nav" and self._nav_depth > 0:
            self._nav_depth -= 1


def _parse_main_nav(html_text: str) -> list[dict[str, str]]:
    parser = _MainNavParser()
    parser.feed(html_text)
    return parser.links


class F2WorkspaceAndFilterModelsE2ETests(unittest.TestCase):
    """Tier 1 & Tier 2 E2E tests for F2 (`StarredMaterial`, `RecentMaterialAccess`, `SavedFilter`)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.user_a = SeedFactory.create_user(
            "f2_user_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="晨",
            last_name="赵",
            must_change_password=False,
        )
        cls.user_b = SeedFactory.create_user(
            "f2_user_b",
            password=DEFAULT_E2E_PASSWORD,
            first_name="航",
            last_name="钱",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f2_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="周",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F2 知识协同组",
            members=[cls.user_a, cls.user_b, cls.staff],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "F2 实验目录", created_by=cls.user_a)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1 (5)
    # ------------------------------------------------------------------

    def test_f2_t1_migration_and_star_model_roundtrip(self) -> None:
        from django.db import connection

        from library.models import StarredMaterial

        tables = set(connection.introspection.table_names())
        self.assertIn("library_starredmaterial", tables)
        self.assertIn("library_recentmaterialaccess", tables)
        self.assertIn("library_savedfilter", tables)

        mat, _ = SeedFactory.create_material_with_version(
            title="F2 Star Persistence Material",
            uploaded_by=self.user_a,
            groups=[self.group],
            folder=self.folder,
            file_name="f2_star.txt",
            file_bytes=make_text_bytes("F2 star persistence payload"),
        )

        client1 = self.server.make_client()
        try:
            client1.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            toggle = client1.post(
                f"/materials/{mat.pk}/star/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(toggle.status_code, 200)
            self.assertEqual(toggle.json(), {"ok": True, "starred": True, "count": 1})
        finally:
            client1.close()

        # Verify persisted across a completely fresh HTTP session
        client2 = self.server.make_client()
        try:
            client2.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            detail = client2.get(f"/materials/{mat.pk}/")
            self.assertEqual(detail.status_code, 200)
            self.assertIn('aria-pressed="true"', detail.text)
            self.assertIn("已星标", detail.text)

            starred_page = client2.get("/workspace/starred/")
            self.assertEqual(starred_page.status_code, 200)
            self.assertIn("F2 Star Persistence Material", starred_page.text)
            self.assertEqual(StarredMaterial.objects.filter(user=self.user_a, material=mat).count(), 1)
        finally:
            client2.close()

    def test_f2_t1_recent_access_records_and_updates_timestamp(self) -> None:
        from library.models import RecentMaterialAccess

        mat_a, _ = SeedFactory.create_material_with_version(
            title="F2 Recent Alpha",
            uploaded_by=self.user_a,
            groups=[self.group],
            folder=self.folder,
            file_name="f2_alpha.txt",
            file_bytes=make_text_bytes("alpha"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F2 Recent Beta",
            uploaded_by=self.user_a,
            groups=[self.group],
            folder=self.folder,
            file_name="f2_beta.txt",
            file_bytes=make_text_bytes("beta"),
        )

        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(client.get(f"/materials/{mat_a.pk}/").status_code, 200)
            time.sleep(0.02)
            self.assertEqual(client.get(f"/materials/{mat_b.pk}/").status_code, 200)
            time.sleep(0.02)
            self.assertEqual(client.get(f"/materials/{mat_a.pk}/").status_code, 200)

            self.assertEqual(RecentMaterialAccess.objects.filter(user=self.user_a, material=mat_a).count(), 1)
            self.assertEqual(RecentMaterialAccess.objects.filter(user=self.user_a, material=mat_b).count(), 1)

            recent = client.get("/workspace/recent/?tab=personal")
            self.assertEqual(recent.status_code, 200)
            pos_a = recent.text.find("F2 Recent Alpha")
            pos_b = recent.text.find("F2 Recent Beta")
            self.assertNotEqual(pos_a, -1)
            self.assertNotEqual(pos_b, -1)
            self.assertLess(pos_a, pos_b)
        finally:
            client.close()

    def test_f2_t1_saved_filter_model_persistence_across_devices(self) -> None:
        client1 = self.server.make_client()
        try:
            client1.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client1.post(
                "/filters/saved/",
                data={
                    "name": "F2 跨设备激光论文",
                    "query_string": f"q=laser&record_type=publication&year=2025&group={self.group.pk}&sort=-document_date",
                },
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(resp.status_code, 201)
            created = resp.json()["filter"]
            self.assertEqual(created["name"], "F2 跨设备激光论文")
            self.assertEqual(created["query_params"]["year"], "2025")
            self.assertEqual(created["query_params"]["record_type"], "publication")
            self.assertEqual(created["query_params"]["sort"], "-document_date")
        finally:
            client1.close()

        client2 = self.server.make_client()
        try:
            client2.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            list_json = client2.get("/filters/saved/", headers={"Accept": "application/json"})
            self.assertEqual(list_json.status_code, 200)
            names = [item["name"] for item in list_json.json()["filters"]]
            self.assertIn("F2 跨设备激光论文", names)

            home_resp = client2.get("/")
            self.assertEqual(home_resp.status_code, 200)
            self.assertIn("F2 跨设备激光论文", home_resp.text)
            self.assertIn("year=2025", home_resp.text)
        finally:
            client2.close()

    def test_f2_t1_star_and_recent_per_user_isolation(self) -> None:
        mat_a, _ = SeedFactory.create_material_with_version(
            title="F2 UserA Private Star Target",
            uploaded_by=self.user_a,
            groups=[self.group],
            folder=self.folder,
            file_name="ua.txt",
            file_bytes=make_text_bytes("user a"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F2 UserB Private Star Target",
            uploaded_by=self.user_b,
            groups=[self.group],
            folder=self.folder,
            file_name="ub.txt",
            file_bytes=make_text_bytes("user b"),
        )

        client_a = self.server.make_client()
        client_b = self.server.make_client()
        try:
            client_a.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client_b.login(self.user_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            client_a.post(
                f"/materials/{mat_a.pk}/star/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            client_a.get(f"/materials/{mat_a.pk}/")

            client_b.post(
                f"/materials/{mat_b.pk}/star/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_b.pk}/",
            )
            client_b.get(f"/materials/{mat_b.pk}/")

            star_a = client_a.get("/workspace/starred/").text
            rec_a = client_a.get("/workspace/recent/?tab=personal").text
            self.assertIn("F2 UserA Private Star Target", star_a)
            self.assertNotIn("F2 UserB Private Star Target", star_a)
            self.assertIn("F2 UserA Private Star Target", rec_a)
            self.assertNotIn("F2 UserB Private Star Target", rec_a)

            star_b = client_b.get("/workspace/starred/").text
            rec_b = client_b.get("/workspace/recent/?tab=personal").text
            self.assertIn("F2 UserB Private Star Target", star_b)
            self.assertNotIn("F2 UserA Private Star Target", star_b)
            self.assertIn("F2 UserB Private Star Target", rec_b)
            self.assertNotIn("F2 UserA Private Star Target", rec_b)
        finally:
            client_a.close()
            client_b.close()

    def test_f2_t1_saved_filter_edit_updates_label_and_query(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = client.post(
                "/filters/saved/",
                data={"name": "F2 Initial Filter", "query_string": "q=alpha&type=pdf"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(created.status_code, 201)
            fid = created.json()["filter"]["id"]

            edited = client.post(
                f"/filters/saved/{fid}/edit/",
                data={"name": "F2 Renamed Filter", "query_string": "q=beta&type=txt&sort=created_at"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/filters/saved/",
            )
            self.assertEqual(edited.status_code, 200)
            flt = edited.json()["filter"]
            self.assertEqual(flt["name"], "F2 Renamed Filter")
            self.assertIn("q=beta", flt["query_string"])
            self.assertIn("type=txt", flt["query_string"])

            page = client.get("/filters/saved/")
            self.assertEqual(page.status_code, 200)
            self.assertIn("F2 Renamed Filter", page.text)
            self.assertNotIn("F2 Initial Filter", page.text)
            self.assertIn("q=beta", page.text)
        finally:
            client.close()

    # ------------------------------------------------------------------
    # Tier 2 (5)
    # ------------------------------------------------------------------

    def test_f2_t2_repeated_star_toggle_idempotent_no_duplicate(self) -> None:
        from library.models import StarredMaterial

        mat, _ = SeedFactory.create_material_with_version(
            title="F2 Rapid Toggle Target",
            uploaded_by=self.user_a,
            groups=[self.group],
            folder=self.folder,
            file_name="toggle.txt",
            file_bytes=make_text_bytes("toggle"),
        )
        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client.get(f"/materials/{mat.pk}/")
            states = []
            for _ in range(5):
                resp = client.post(
                    f"/materials/{mat.pk}/star/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from=f"/materials/{mat.pk}/",
                )
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                states.append((body["starred"], body["count"]))
                self.assertLessEqual(StarredMaterial.objects.filter(user=self.user_a, material=mat).count(), 1)
            self.assertEqual(states, [(True, 1), (False, 0), (True, 1), (False, 0), (True, 1)])
        finally:
            client.close()

    def test_f2_t2_saved_filter_empty_or_oversize_label_rejected(self) -> None:
        from library.models import SavedFilter

        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            blank_json = client.post(
                "/filters/saved/",
                data={"name": "   ", "query_string": "q=valid"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(blank_json.status_code, 400)
            self.assertFalse(blank_json.json()["ok"])

            blank_html = client.post(
                "/filters/saved/",
                data={"name": "", "query_string": "q=valid", "next": "/filters/saved/"},
                allow_redirects=True,
                csrf_from="/",
            )
            self.assertEqual(blank_html.status_code, 200)
            self.assertIn("请输入筛选组合名称", blank_html.text)

            oversize_name = "X" * 150
            over_resp = client.post(
                "/filters/saved/",
                data={"name": oversize_name, "query_string": "q=oversize"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(over_resp.status_code, 201)
            saved_name = over_resp.json()["filter"]["name"]
            self.assertEqual(len(saved_name), 80)
            self.assertFalse(SavedFilter.objects.filter(user=self.user_a, name="").exists())
        finally:
            client.close()

    def test_f2_t2_saved_filter_invalid_or_unsafe_query_sanitized(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            only_unknown = client.post(
                "/filters/saved/",
                data={"name": "OnlyUnknown", "query_string": "unknown_key=1&foo=bar"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(only_unknown.status_code, 400)

            xss_resp = client.post(
                "/filters/saved/",
                data={
                    "name": "F2 <script>alert(1)</script> Filter",
                    "query_string": "?q=<script>alert(1)</script>&evil_param=1&type=pdf",
                },
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(xss_resp.status_code, 201)
            data = xss_resp.json()["filter"]
            self.assertNotIn("evil_param", data["query_string"])
            self.assertIn("type=pdf", data["query_string"])

            page = client.get("/filters/saved/")
            self.assertEqual(page.status_code, 200)
            self.assertNotIn("<script>alert(1)</script>", page.text)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page.text)
        finally:
            client.close()

    def test_f2_t2_star_and_recent_cascade_on_soft_delete(self) -> None:
        sub_folder = SeedFactory.create_folder(self.group, "F2 Cascade Folder", created_by=self.staff)
        mat_direct, _ = SeedFactory.create_material_with_version(
            title="F2 SoftDelete Direct Material",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            file_name="direct.txt",
            file_bytes=make_text_bytes("direct"),
        )
        mat_in_folder, _ = SeedFactory.create_material_with_version(
            title="F2 SoftDelete Folder Child",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=sub_folder,
            file_name="child.txt",
            file_bytes=make_text_bytes("child"),
        )

        client_a = self.server.make_client()
        client_staff = self.server.make_client()
        try:
            client_a.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client_staff.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            for m in (mat_direct, mat_in_folder):
                client_a.get(f"/materials/{m.pk}/")
                client_a.post(
                    f"/materials/{m.pk}/star/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from=f"/materials/{m.pk}/",
                )

            # Soft-delete mat_direct and sub_folder via HTTP POST
            del_m = client_staff.post(
                f"/materials/{mat_direct.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_direct.pk}/",
            )
            self.assertEqual(del_m.status_code, 302)
            del_f = client_staff.post(
                f"/projects/{self.group.pk}/folders/{sub_folder.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/projects/{self.group.pk}/files/{sub_folder.pk}/",
            )
            self.assertEqual(del_f.status_code, 302)

            starred_hidden = client_a.get("/workspace/starred/").text
            recent_hidden = client_a.get("/workspace/recent/").text
            self.assertNotIn("F2 SoftDelete Direct Material", starred_hidden)
            self.assertNotIn("F2 SoftDelete Folder Child", starred_hidden)
            self.assertNotIn("F2 SoftDelete Direct Material", recent_hidden)
            self.assertNotIn("F2 SoftDelete Folder Child", recent_hidden)

            # Restore both and verify visibility returns
            self.assertEqual(
                client_staff.post(
                    f"/materials/{mat_direct.pk}/restore/", data={}, allow_redirects=False, csrf_from="/recycle-bin/"
                ).status_code,
                302,
            )
            self.assertEqual(
                client_staff.post(
                    f"/folders/{sub_folder.pk}/restore/", data={}, allow_redirects=False, csrf_from="/recycle-bin/"
                ).status_code,
                302,
            )

            starred_restored = client_a.get("/workspace/starred/").text
            recent_restored = client_a.get("/workspace/recent/").text
            self.assertIn("F2 SoftDelete Direct Material", starred_restored)
            self.assertIn("F2 SoftDelete Folder Child", starred_restored)
            self.assertIn("F2 SoftDelete Direct Material", recent_restored)
            self.assertIn("F2 SoftDelete Folder Child", recent_restored)
        finally:
            client_a.close()
            client_staff.close()

    def test_f2_t2_saved_filter_cross_user_edit_delete_blocked(self) -> None:
        from library.models import SavedFilter

        client_a = self.server.make_client()
        client_b = self.server.make_client()
        try:
            client_a.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client_a.post(
                "/filters/saved/",
                data={"name": "UserA Secret Preset", "query_string": "q=secret"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(resp.status_code, 201)
            fid = resp.json()["filter"]["id"]

            client_b.login(self.user_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            edit_404 = client_b.post(
                f"/filters/saved/{fid}/edit/",
                data={"name": "Hijacked"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/filters/saved/",
            )
            self.assertEqual(edit_404.status_code, 404)

            del_404 = client_b.post(
                f"/filters/saved/{fid}/delete/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/filters/saved/",
            )
            self.assertEqual(del_404.status_code, 404)

            sf = SavedFilter.objects.get(pk=fid)
            self.assertEqual(sf.name, "UserA Secret Preset")
        finally:
            client_a.close()
            client_b.close()


class F3CollaborationModelsE2ETests(unittest.TestCase):
    """Tier 1 & Tier 2 E2E tests for F3 (`MaterialAnnotation`, `MaterialRelation`)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.author = SeedFactory.create_user(
            "f3_author",
            password=DEFAULT_E2E_PASSWORD,
            first_name="轩",
            last_name="吴",
            must_change_password=False,
        )
        cls.peer = SeedFactory.create_user(
            "f3_peer",
            password=DEFAULT_E2E_PASSWORD,
            first_name="婷",
            last_name="郑",
            must_change_password=False,
        )
        cls.outsider = SeedFactory.create_user(
            "f3_outsider",
            password=DEFAULT_E2E_PASSWORD,
            first_name="外",
            last_name="王",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f3_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="冯",
            must_change_password=False,
        )
        cls.group_shared = SeedFactory.create_group(
            "F3 协同实验组",
            members=[cls.author, cls.peer, cls.staff],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.group_private = SeedFactory.create_group(
            "F3 隔离私密组",
            members=[cls.outsider, cls.staff],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group_shared, "F3 资料目录", created_by=cls.author)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1 (5)
    # ------------------------------------------------------------------

    def test_f3_t1_annotation_persists_with_version_binding(self) -> None:
        mat, v1 = SeedFactory.create_material_with_version(
            title="F3 Versioned Annotation Doc",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="f3_v1.txt",
            file_bytes=make_text_bytes("version 1 content"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            ann1 = client.post(
                f"/materials/{mat.pk}/annotations/",
                data={"version_id": str(v1.pk), "body": "Note bound specifically to v1"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(ann1.status_code, 201)
            self.assertEqual(ann1.json()["annotation"]["version_number"], 1)

            rep = client.post_multipart(
                f"/materials/{mat.pk}/replace/",
                files={"file": ("f3_v2.txt", make_text_bytes("version 2 content"), "text/plain")},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(rep.status_code, 302)
            mat.refresh_from_db()
            v2 = mat.current_version
            self.assertEqual(v2.version_number, 2)

            ann2 = client.post(
                f"/materials/{mat.pk}/annotations/",
                data={"version_id": str(v2.pk), "body": "Note bound specifically to v2"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(ann2.status_code, 201)
            self.assertEqual(ann2.json()["annotation"]["version_number"], 2)

            all_html = client.get(f"/materials/{mat.pk}/").text
            self.assertIn("Note bound specifically to v1", all_html)
            self.assertIn("Note bound specifically to v2", all_html)

            v1_only = client.get(f"/materials/{mat.pk}/?ann_version=1").text
            self.assertIn("Note bound specifically to v1", v1_only)
            self.assertNotIn("Note bound specifically to v2", v1_only)
        finally:
            client.close()

    def test_f3_t1_annotation_edit_and_delete_updates_state(self) -> None:
        mat, v1 = SeedFactory.create_material_with_version(
            title="F3 Annotation Edit Delete Doc",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="f3_ed.txt",
            file_bytes=make_text_bytes("edit delete"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = client.post(
                f"/materials/{mat.pk}/annotations/",
                data={"version_id": str(v1.pk), "body": "Original annotation body"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(created.status_code, 201)
            ann_id = created.json()["annotation"]["id"]

            edited = client.post(
                f"/annotations/{ann_id}/edit/",
                data={"body": "Updated annotation body"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(edited.status_code, 200)
            self.assertEqual(edited.json()["annotation"]["body"], "Updated annotation body")

            detail_after_edit = client.get(f"/materials/{mat.pk}/").text
            self.assertIn("Updated annotation body", detail_after_edit)
            self.assertNotIn("Original annotation body", detail_after_edit)
            self.assertIn("编辑", detail_after_edit)

            deleted = client.post(
                f"/annotations/{ann_id}/delete/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(deleted.status_code, 200)
            self.assertEqual(deleted.json()["deleted_id"], ann_id)

            detail_after_delete = client.get(f"/materials/{mat.pk}/").text
            self.assertNotIn("Updated annotation body", detail_after_delete)
        finally:
            client.close()

    def test_f3_t1_bidirectional_relation_appears_on_both_materials(self) -> None:
        mat_paper, _ = SeedFactory.create_material_with_version(
            title="F3 Bidirectional Paper",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            record_type="publication",
            file_name="paper.pdf",
            file_bytes=make_pdf_bytes("paper"),
        )
        mat_dataset, _ = SeedFactory.create_material_with_version(
            title="F3 Bidirectional Dataset",
            uploaded_by=self.peer,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="dataset.csv",
            file_bytes=make_text_bytes("a,b\n1,2\n"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post(
                f"/materials/{mat_paper.pk}/relations/",
                data={"target_material_id": str(mat_dataset.pk), "relation_type": "paper_dataset"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_paper.pk}/",
            )
            self.assertEqual(resp.status_code, 201)

            detail_a = client.get(f"/materials/{mat_paper.pk}/").text
            detail_b = client.get(f"/materials/{mat_dataset.pk}/").text
            self.assertIn("F3 Bidirectional Dataset", detail_a)
            self.assertIn("论文 ↔ 数据集", detail_a)
            self.assertIn("F3 Bidirectional Paper", detail_b)
            self.assertIn("论文 ↔ 数据集", detail_b)
        finally:
            client.close()

    def test_f3_t1_relation_delete_removes_both_directions(self) -> None:
        mat_a, _ = SeedFactory.create_material_with_version(
            title="F3 RelDelete Source",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="rel_a.txt",
            file_bytes=make_text_bytes("rel a"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F3 RelDelete Target",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="rel_b.txt",
            file_bytes=make_text_bytes("rel b"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = client.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "paper_code"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(created.status_code, 201)
            rel_id = created.json()["relation"]["id"]

            # Delete from the reverse side (mat_b)
            deleted = client.post(
                f"/materials/{mat_b.pk}/relations/{rel_id}/delete/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_b.pk}/",
            )
            self.assertEqual(deleted.status_code, 200)
            self.assertEqual(deleted.json()["deleted_id"], rel_id)

            detail_a = client.get(f"/materials/{mat_a.pk}/").text
            detail_b = client.get(f"/materials/{mat_b.pk}/").text
            self.assertNotIn("data-relation-list", detail_a)
            self.assertIn("暂无可访问的关联资料", detail_a)
            self.assertNotIn("data-relation-list", detail_b)
            self.assertIn("暂无可访问的关联资料", detail_b)
        finally:
            client.close()

    def test_f3_t1_annotation_and_relation_survive_material_metadata_edit(self) -> None:
        cat = SeedFactory.create_category("F3 协同分类")
        mat_a, v1 = SeedFactory.create_material_with_version(
            title="F3 Survive Edit A",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="surv_a.txt",
            file_bytes=make_text_bytes("survive a"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F3 Survive Edit B",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="surv_b.txt",
            file_bytes=make_text_bytes("survive b"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            ann = client.post(
                f"/materials/{mat_a.pk}/annotations/",
                data={"version_id": str(v1.pk), "body": "Persistent annotation across edit"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(ann.status_code, 201)
            rel = client.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(rel.status_code, 201)

            mat_a.refresh_from_db()
            token = str(int(mat_a.updated_at.timestamp() * 1_000_000))
            edit_resp = client.post(
                f"/materials/{mat_a.pk}/edit/",
                data={
                    "expected_updated_at": token,
                    "title": "F3 Survive Edit A Updated",
                    "description": "Updated description",
                    "category": str(cat.pk),
                    "tags": "e2e,survive",
                    "record_type": "material",
                    "groups": [str(self.group_shared.pk)],
                    "folder": str(self.folder.pk),
                },
                allow_redirects=False,
                csrf_from=f"/materials/{mat_a.pk}/edit/",
            )
            self.assertEqual(edit_resp.status_code, 302)

            detail_a = client.get(f"/materials/{mat_a.pk}/").text
            detail_b = client.get(f"/materials/{mat_b.pk}/").text
            self.assertIn("F3 Survive Edit A Updated", detail_a)
            self.assertIn("Persistent annotation across edit", detail_a)
            self.assertIn("F3 Survive Edit B", detail_a)
            self.assertIn("F3 Survive Edit A Updated", detail_b)
        finally:
            client.close()

    # ------------------------------------------------------------------
    # Tier 2 (5)
    # ------------------------------------------------------------------

    def test_f3_t2_self_relation_prevented(self) -> None:
        from library.models import MaterialRelation

        mat, _ = SeedFactory.create_material_with_version(
            title="F3 Self Loop Guard",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="self_loop.txt",
            file_bytes=make_text_bytes("self loop"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            json_resp = client.post(
                f"/materials/{mat.pk}/relations/",
                data={"target_material_id": str(mat.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(json_resp.status_code, 400)
            self.assertIn("不能与自身建立关联", json_resp.json()["error"])

            html_resp = client.post(
                f"/materials/{mat.pk}/relations/",
                data={"target_material_id": str(mat.pk), "relation_type": "related"},
                allow_redirects=True,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(html_resp.status_code, 200)
            self.assertIn("资料不能与自身建立关联", html_resp.text)
            self.assertEqual(MaterialRelation.objects.filter(from_material=mat, to_material=mat).count(), 0)
        finally:
            client.close()

    def test_f3_t2_duplicate_relation_reverse_direction_prevented(self) -> None:
        from django.db.models import Q

        from library.models import MaterialRelation

        mat_a, _ = SeedFactory.create_material_with_version(
            title="F3 Dup Rel A",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="dupa.txt",
            file_bytes=make_text_bytes("dupa"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F3 Dup Rel B",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="dupb.txt",
            file_bytes=make_text_bytes("dupb"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            first = client.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "paper_slides"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(first.status_code, 201)
            self.assertTrue(first.json()["created"])

            reverse = client.post(
                f"/materials/{mat_b.pk}/relations/",
                data={"target_material_id": str(mat_a.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_b.pk}/",
            )
            self.assertEqual(reverse.status_code, 200)
            self.assertFalse(reverse.json()["created"])

            count = MaterialRelation.objects.filter(
                Q(from_material=mat_a, to_material=mat_b) | Q(from_material=mat_b, to_material=mat_a)
            ).count()
            self.assertEqual(count, 1)
        finally:
            client.close()

    def test_f3_t2_empty_or_xss_annotation_body_handled(self) -> None:
        mat, v1 = SeedFactory.create_material_with_version(
            title="F3 XSS Annotation Guard",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="xss_ann.txt",
            file_bytes=make_text_bytes("xss"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            empty_resp = client.post(
                f"/materials/{mat.pk}/annotations/",
                data={"version_id": str(v1.pk), "body": "   \t\n  "},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(empty_resp.status_code, 400)

            xss_payload = "<script>alert(1)</script><img src=x onerror=alert(1)>"
            xss_resp = client.post(
                f"/materials/{mat.pk}/annotations/",
                data={"version_id": str(v1.pk), "body": xss_payload},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(xss_resp.status_code, 201)

            detail_html = client.get(f"/materials/{mat.pk}/").text
            self.assertNotIn("<script>alert(1)</script>", detail_html)
            self.assertNotIn("<img src=x onerror=alert(1)>", detail_html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", detail_html)
        finally:
            client.close()

    def test_f3_t2_annotation_version_mismatch_cross_material_rejected(self) -> None:
        from library.models import MaterialAnnotation

        mat_a, _ = SeedFactory.create_material_with_version(
            title="F3 Mismatch Mat A",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="m_a.txt",
            file_bytes=make_text_bytes("a"),
        )
        mat_b, v_b = SeedFactory.create_material_with_version(
            title="F3 Mismatch Mat B",
            uploaded_by=self.author,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="m_b.txt",
            file_bytes=make_text_bytes("b"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            cross = client.post(
                f"/materials/{mat_a.pk}/annotations/",
                data={"version_id": str(v_b.pk), "body": "Cross-material version injection"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(cross.status_code, 404)

            bad_id = client.post(
                f"/materials/{mat_a.pk}/annotations/",
                data={"version_id": "not-an-int", "body": "Bad version id"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(bad_id.status_code, 404)
            self.assertEqual(MaterialAnnotation.objects.filter(material=mat_a).count(), 0)
        finally:
            client.close()

    def test_f3_t2_relation_hidden_when_target_soft_deleted_or_unauthorized(self) -> None:
        mat_a, _ = SeedFactory.create_material_with_version(
            title="F3 Anchor Material",
            uploaded_by=self.staff,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="anchor.txt",
            file_bytes=make_text_bytes("anchor"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F3 Secret Target Material",
            uploaded_by=self.staff,
            groups=[self.group_shared],
            folder=self.folder,
            file_name="target.txt",
            file_bytes=make_text_bytes("target"),
        )

        client_staff = self.server.make_client()
        client_author = self.server.make_client()
        try:
            client_staff.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client_author.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            link = client_staff.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(link.status_code, 201)
            self.assertIn("F3 Secret Target Material", client_author.get(f"/materials/{mat_a.pk}/").text)

            # 1) Soft-delete target mat_b -> hidden on mat_a
            client_staff.post(
                f"/materials/{mat_b.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_b.pk}/",
            )
            self.assertNotIn("F3 Secret Target Material", client_author.get(f"/materials/{mat_a.pk}/").text)

            # 2) Restore mat_b, then move mat_b solely to group_private (author lacks access)
            client_staff.post(
                f"/materials/{mat_b.pk}/restore/", data={}, allow_redirects=False, csrf_from="/recycle-bin/"
            )
            self.assertIn("F3 Secret Target Material", client_author.get(f"/materials/{mat_a.pk}/").text)

            mat_b.groups.set([self.group_private])
            mat_b.folder = None
            mat_b.save(update_fields=["folder"])
            self.assertNotIn("F3 Secret Target Material", client_author.get(f"/materials/{mat_a.pk}/").text)
        finally:
            client_staff.close()
            client_author.close()


class F5WorkspaceViewsE2ETests(unittest.TestCase):
    """Tier 1 & Tier 2 E2E tests for F5 (`/workspace/starred/`, `/workspace/recent/`, star toggle, sidebar)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "f5_ws_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="星",
            last_name="孙",
            must_change_password=False,
        )
        cls.peer = SeedFactory.create_user(
            "f5_ws_peer",
            password=DEFAULT_E2E_PASSWORD,
            first_name="月",
            last_name="冯",
            must_change_password=False,
        )
        cls.outsider = SeedFactory.create_user(
            "f5_ws_outsider",
            password=DEFAULT_E2E_PASSWORD,
            first_name="客",
            last_name="陈",
            must_change_password=False,
        )
        cls.forced_pw_user = SeedFactory.create_user(
            "f5_ws_forced",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=True,
        )
        cls.group = SeedFactory.create_group(
            "F5 工作台协作组",
            members=[cls.member, cls.peer],
            managers=[cls.peer],
            with_default_folder=True,
            created_by=cls.peer,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "F5 工作台目录", created_by=cls.member)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1 (5)
    # ------------------------------------------------------------------

    def test_f5_t1_star_toggle_from_detail_and_starred_page(self) -> None:
        mat, _ = SeedFactory.create_material_with_version(
            title="F5 Playwright Star Toggle Item",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            file_name="f5_star.txt",
            file_bytes=make_text_bytes("star toggle"),
        )
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "networkidle" });
const toggleBtn = page.locator("[data-star-toggle]");
const initialPressed = await toggleBtn.getAttribute("aria-pressed");
if (initialPressed !== "false") throw new Error(`Expected initial aria-pressed=false, got ${initialPressed}`);

await Promise.all([
  page.waitForResponse((r) => r.url().includes(`/materials/${payload.materialId}/star/`) && r.status() === 200),
  toggleBtn.click(),
]);

const pressedAfter = await toggleBtn.getAttribute("aria-pressed");
const labelAfter = (await page.locator("[data-star-label]").textContent()).trim();
const countAfter = (await page.locator("[data-star-count]").textContent()).trim();
if (pressedAfter !== "true" || labelAfter !== "已星标" || countAfter !== "1") {
  throw new Error(`Unexpected star state after toggle: pressed=${pressedAfter}, label=${labelAfter}, count=${countAfter}`);
}

await page.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "networkidle" });
const starredText = await page.locator("main").textContent();
if (!starredText.includes(payload.materialTitle)) {
  throw new Error("Starred material missing on /workspace/starred/");
}

// Unstar directly from /workspace/starred/
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.locator("form.inline-action-form button", { hasText: "取消星标" }).first().click(),
]);
const starredAfterUnstar = await page.locator("main").textContent();
if (starredAfterUnstar.includes(payload.materialTitle)) {
  throw new Error("Material still present on /workspace/starred/ after unstarring");
}
if (pageErrors.length) throw new Error(`Uncaught pageerrors: ${pageErrors.join("; ")}`);
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
                "materialId": mat.pk,
                "materialTitle": mat.title,
            },
        )

    def test_f5_t1_recent_personal_and_team_activity_views(self) -> None:
        mat_x, _ = SeedFactory.create_material_with_version(
            title="F5 Personal Visit Material X",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            file_name="mat_x.txt",
            file_bytes=make_text_bytes("material x"),
        )
        mat_y, _ = SeedFactory.create_material_with_version(
            title="F5 Peer Update Material Y",
            uploaded_by=self.peer,
            groups=[self.group],
            folder=self.folder,
            file_name="mat_y.txt",
            file_bytes=make_text_bytes("material y"),
        )

        client_member = self.server.make_client()
        client_peer = self.server.make_client()
        try:
            client_member.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client_peer.login(self.peer.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            self.assertEqual(client_member.get(f"/materials/{mat_x.pk}/").status_code, 200)
            self.assertEqual(client_peer.get(f"/materials/{mat_y.pk}/").status_code, 200)

            personal_tab = client_member.get("/workspace/recent/?tab=personal")
            self.assertEqual(personal_tab.status_code, 200)
            self.assertIn("F5 Personal Visit Material X", personal_tab.text)
            self.assertNotIn("F5 Peer Update Material Y", personal_tab.text)

            team_tab = client_member.get("/workspace/recent/?tab=team")
            self.assertEqual(team_tab.status_code, 200)
            self.assertIn("F5 Peer Update Material Y", team_tab.text)

            all_tab = client_member.get("/workspace/recent/")
            self.assertEqual(all_tab.status_code, 200)
            self.assertIn("F5 Personal Visit Material X", all_tab.text)
            self.assertIn("F5 Peer Update Material Y", all_tab.text)
        finally:
            client_member.close()
            client_peer.close()

    def test_f5_t1_sidebar_navigation_and_unique_aria_current(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for route in ("/workspace/starred/", "/workspace/recent/"):
                resp = client.get(route)
                self.assertEqual(resp.status_code, 200)
                links = _parse_main_nav(resp.text)
                hrefs = {item["href"] for item in links}
                self.assertIn("/workspace/starred/", hrefs)
                self.assertIn("/workspace/recent/", hrefs)
                active = [item["href"] for item in links if item["aria_current"] == "page"]
                self.assertEqual(active, [route], f"Expected single aria-current='page' on {route}, got {active}")
        finally:
            client.close()

    def test_f5_t1_starred_and_recent_no_js_form_submission(self) -> None:
        mat, _ = SeedFactory.create_material_with_version(
            title="F5 NoJS Star Target",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            file_name="nojs_star.txt",
            file_bytes=make_text_bytes("nojs star"),
        )
        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "load" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('[data-star-toggle]'),
]);
const label = (await page.locator('[data-star-label]').textContent()).trim();
if (label !== "已星标") throw new Error(`Expected no-JS star label '已星标', got ${label}`);

await page.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "load" });
if (!(await page.locator("main").textContent()).includes(payload.materialTitle)) {
  throw new Error("Starred material missing on /workspace/starred/ in no-JS mode");
}

await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.locator('form.inline-action-form button', { hasText: "取消星标" }).first().click(),
]);
if ((await page.locator("main").textContent()).includes(payload.materialTitle)) {
  throw new Error("Material still listed after no-JS unstar");
}

await page.goto(`${payload.baseUrl}/workspace/recent/`, { waitUntil: "load" });
if (!(await page.locator("main").textContent()).includes(payload.materialTitle)) {
  throw new Error("Visited material missing on /workspace/recent/ in no-JS mode");
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
                "materialId": mat.pk,
                "materialTitle": mat.title,
            },
        )

    def test_f5_t1_public_group_material_star_and_team_activity(self) -> None:
        public_group = SeedFactory.seed_public_group("F5 公共资料库")
        pub_mat, _ = SeedFactory.create_material_with_version(
            title="F5 Public Group Shared Handbook",
            uploaded_by=self.peer,
            groups=[public_group],
            file_name="public_handbook.txt",
            file_bytes=make_text_bytes("public handbook"),
        )
        client_peer = self.server.make_client()
        client_outsider = self.server.make_client()
        try:
            client_peer.login(self.peer.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(client_peer.get(f"/materials/{pub_mat.pk}/").status_code, 200)

            client_outsider.login(self.outsider.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            star_resp = client_outsider.post(
                f"/materials/{pub_mat.pk}/star/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{pub_mat.pk}/",
            )
            self.assertEqual(star_resp.status_code, 200)
            self.assertTrue(star_resp.json()["starred"])

            self.assertIn("F5 Public Group Shared Handbook", client_outsider.get("/workspace/starred/").text)
            self.assertIn("F5 Public Group Shared Handbook", client_outsider.get("/workspace/recent/").text)
        finally:
            client_peer.close()
            client_outsider.close()

    # ------------------------------------------------------------------
    # Tier 2 (5)
    # ------------------------------------------------------------------

    def test_f5_t2_group_membership_revoked_hides_starred_and_recent(self) -> None:
        rev_user = SeedFactory.create_user("f5_revoked_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        rev_group = SeedFactory.create_group("F5 撤销权限组", members=[rev_user, self.peer], created_by=self.peer)
        mat, _ = SeedFactory.create_material_with_version(
            title="F5 Revocation Target Material",
            uploaded_by=self.peer,
            groups=[rev_group],
            file_name="revoked.txt",
            file_bytes=make_text_bytes("secret revoked"),
        )
        client = self.server.make_client()
        try:
            client.login(rev_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(client.get(f"/materials/{mat.pk}/").status_code, 200)
            self.assertEqual(
                client.post(
                    f"/materials/{mat.pk}/star/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from=f"/materials/{mat.pk}/",
                ).status_code,
                200,
            )
            self.assertIn("F5 Revocation Target Material", client.get("/workspace/starred/").text)
            self.assertIn("F5 Revocation Target Material", client.get("/workspace/recent/").text)

            # Revoke membership
            rev_group.members.remove(rev_user)

            self.assertNotIn("F5 Revocation Target Material", client.get("/workspace/starred/").text)
            self.assertNotIn("F5 Revocation Target Material", client.get("/workspace/recent/").text)
            self.assertNotIn("F5 Revocation Target Material", client.get("/workspace/recent/?tab=personal").text)
            self.assertNotIn("F5 Revocation Target Material", client.get("/workspace/recent/?tab=team").text)
            self.assertEqual(client.get(f"/materials/{mat.pk}/").status_code, 404)
            self.assertEqual(
                client.post(
                    f"/materials/{mat.pk}/star/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/",
                ).status_code,
                404,
            )
        finally:
            client.close()

    def test_f5_t2_inactive_group_and_soft_deleted_folder_hidden(self) -> None:
        grp_active = SeedFactory.create_group("F5 停用测试组", members=[self.member], created_by=self.member)
        mat_grp, _ = SeedFactory.create_material_with_version(
            title="F5 Inactive Group Material",
            uploaded_by=self.member,
            groups=[grp_active],
            file_name="inact.txt",
            file_bytes=make_text_bytes("inactive group"),
        )
        temp_folder = SeedFactory.create_folder(self.group, "F5 软删文件夹", created_by=self.peer)
        mat_fld, _ = SeedFactory.create_material_with_version(
            title="F5 SoftDeleted Folder Material",
            uploaded_by=self.member,
            groups=[self.group],
            folder=temp_folder,
            file_name="fld.txt",
            file_bytes=make_text_bytes("folder deleted"),
        )
        client = self.server.make_client()
        client_peer = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client_peer.login(self.peer.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for m in (mat_grp, mat_fld):
                client.get(f"/materials/{m.pk}/")
                client.post(
                    f"/materials/{m.pk}/star/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from=f"/materials/{m.pk}/",
                )

            # Soft-delete folder
            from django.utils import timezone

            temp_folder.deleted_at = timezone.now()
            temp_folder.save(update_fields=["deleted_at"])
            # Deactivate group
            grp_active.is_active = False
            grp_active.save(update_fields=["is_active"])

            starred = client.get("/workspace/starred/").text
            recent = client.get("/workspace/recent/").text
            self.assertNotIn("F5 Inactive Group Material", starred)
            self.assertNotIn("F5 SoftDeleted Folder Material", starred)
            self.assertNotIn("F5 Inactive Group Material", recent)
            self.assertNotIn("F5 SoftDeleted Folder Material", recent)
        finally:
            client.close()
            client_peer.close()

    def test_f5_t2_anonymous_and_forced_password_redirect(self) -> None:
        anon = self.server.make_client()
        forced = self.server.make_client()
        try:
            for path in ("/workspace/starred/", "/workspace/recent/"):
                r = anon.get(path, allow_redirects=False)
                self.assertEqual(r.status_code, 302)
                self.assertIn("/login/", r.headers.get("Location", ""))

            star_anon = anon.post("/materials/1/star/", data={}, allow_redirects=False, csrf_from="/login/")
            self.assertEqual(star_anon.status_code, 302)
            self.assertIn("/login/", star_anon.headers.get("Location", ""))

            forced.login(self.forced_pw_user.username, DEFAULT_E2E_PASSWORD, expect_success=False)
            for path in ("/workspace/starred/", "/workspace/recent/"):
                r = forced.get(path, allow_redirects=False)
                self.assertEqual(r.status_code, 302)
                self.assertIn("/password/change/", r.headers.get("Location", ""))
        finally:
            anon.close()
            forced.close()

    def test_f5_t2_star_unauthorized_material_returns_404_and_csrf_enforced(self) -> None:
        priv_group = SeedFactory.create_group("F5 严格隔离组", members=[self.outsider], created_by=self.outsider)
        priv_mat, _ = SeedFactory.create_material_with_version(
            title="F5 Outsider Only Material",
            uploaded_by=self.outsider,
            groups=[priv_group],
            file_name="priv.txt",
            file_bytes=make_text_bytes("private"),
        )
        auth_mat, _ = SeedFactory.create_material_with_version(
            title="F5 CSRF Check Material",
            uploaded_by=self.member,
            groups=[self.group],
            file_name="csrf.txt",
            file_bytes=make_text_bytes("csrf"),
        )
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            unauth_resp = client.post(
                f"/materials/{priv_mat.pk}/star/",
                data={},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(unauth_resp.status_code, 404)

            no_csrf = client.post(f"/materials/{auth_mat.pk}/star/", data={}, omit_csrf=True)
            self.assertEqual(no_csrf.status_code, 403)
        finally:
            client.close()

    def test_f5_t2_workspace_empty_states_rendered_cleanly(self) -> None:
        empty_srv = LiveE2EServer(isolated=True).start()
        try:
            fresh = SeedFactory.create_user("f5_empty_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
            SeedFactory.create_group("F5 空工作台组", members=[fresh], created_by=fresh)
            client = empty_srv.make_client()
            try:
                client.login(fresh.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                starred = client.get("/workspace/starred/")
                self.assertEqual(starred.status_code, 200)
                self.assertIn("暂无星标资料", starred.text)

                recent = client.get("/workspace/recent/")
                self.assertEqual(recent.status_code, 200)
                self.assertIn("暂无个人访问记录", recent.text)
                self.assertIn("暂无团队访问记录", recent.text)
            finally:
                client.close()
        finally:
            empty_srv.stop()


class F6SavedFiltersE2ETests(unittest.TestCase):
    """Tier 1 & Tier 2 E2E tests for F6 (Server-Synced `SavedFilter` + `localStorage` fallback)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.user_a = SeedFactory.create_user(
            "f6_user_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="滤",
            last_name="吴",
            must_change_password=False,
        )
        cls.user_b = SeedFactory.create_user(
            "f6_user_b",
            password=DEFAULT_E2E_PASSWORD,
            first_name="隔",
            last_name="郑",
            must_change_password=False,
        )
        cls.group_a = SeedFactory.create_group(
            "F6 光电实验组",
            members=[cls.user_a, cls.user_b],
            managers=[cls.user_a],
            with_default_folder=True,
            created_by=cls.user_a,
        )
        cls.group_b = SeedFactory.create_group(
            "F6 独立课题组",
            members=[cls.user_a],
            managers=[cls.user_a],
            with_default_folder=True,
            created_by=cls.user_a,
        )
        cls.folder_b = SeedFactory.create_folder(cls.group_b, "F6 独立目录", created_by=cls.user_a)
        cls.cat = SeedFactory.create_category("F6 测试类别")
        cls.mat_optical, _ = SeedFactory.create_material_with_version(
            title="F6 Optical Resonator Study",
            uploaded_by=cls.user_a,
            groups=[cls.group_a],
            category=cls.cat,
            record_type="publication",
            file_name="optical.pdf",
            file_bytes=make_pdf_bytes("optical resonator"),
        )
        cls.mat_other, _ = SeedFactory.create_material_with_version(
            title="F6 Acoustic Calibration Notes",
            uploaded_by=cls.user_a,
            groups=[cls.group_a],
            record_type="material",
            file_name="acoustic.txt",
            file_bytes=make_text_bytes("acoustic calibration"),
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1 (5)
    # ------------------------------------------------------------------

    def test_f6_t1_create_saved_filter_via_ui_and_sync_to_second_context(self) -> None:
        scenario_js = r"""
// Context A: login, filter, click [data-save-preset]
const ctxA = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const pageA = await ctxA.newPage();
await pageA.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await pageA.fill('input[name="username"]', payload.username);
await pageA.fill('input[name="password"]', payload.password);
await Promise.all([
  pageA.waitForURL((u) => !u.pathname.includes("/login/")),
  pageA.click('button[type="submit"]'),
]);

await pageA.goto(`${payload.baseUrl}/?q=Optical&record_type=publication`, { waitUntil: "networkidle" });
await pageA.click("[data-save-preset]");
await pageA.waitForSelector("#save-filter-name");
await Promise.all([
  pageA.waitForResponse((r) => r.url().includes("/filters/saved/") && r.request().method() === "POST" && r.status() === 201),
  pageA.click('.save-filter-form button[type="submit"]'),
]);
await pageA.waitForSelector('[data-preset-chip][data-filter-id]');
await ctxA.close();

// Context B (clean localStorage): login and verify preset synced from server
const ctxB = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const pageB = await ctxB.newPage();
await pageB.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await pageB.fill('input[name="username"]', payload.username);
await pageB.fill('input[name="password"]', payload.password);
await Promise.all([
  pageB.waitForURL((u) => !u.pathname.includes("/login/")),
  pageB.click('button[type="submit"]'),
]);
await pageB.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
const chipCount = await pageB.locator('[data-preset-chip][data-query*="q=Optical"]').count();
if (chipCount < 1) throw new Error("Expected server-synced preset chip in fresh Context B");
await ctxB.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user_a.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    def test_f6_t1_apply_saved_filter_restores_exact_query_facets(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post(
                "/filters/saved/",
                data={
                    "name": "F6 Exact Facets Preset",
                    "query_string": f"q=Optical&type=pdf&group={self.group_a.pk}&category={self.cat.pk}",
                },
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(resp.status_code, 201)
        finally:
            client.close()

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

const link = page.locator('[data-preset-chip] a', { hasText: "F6 Exact Facets Preset" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  link.click(),
]);

const url = new URL(page.url());
if (url.searchParams.get("q") !== "Optical" || url.searchParams.get("type") !== "pdf") {
  throw new Error(`Unexpected applied query params: ${page.url()}`);
}
if ((await page.inputValue("#search-query")) !== "Optical") {
  throw new Error("Search query input not restored");
}
if ((await page.inputValue("#search-group")) !== String(payload.groupId)) {
  throw new Error("Group select not restored");
}
const resultsText = await page.locator("#material-results-list").textContent();
if (!resultsText.includes("F6 Optical Resonator Study") || resultsText.includes("F6 Acoustic Calibration Notes")) {
  throw new Error("Filtered results do not match saved filter facets");
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user_a.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupId": self.group_a.pk,
            },
        )

    def test_f6_t1_edit_saved_filter_name_persists_server_side(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post(
                "/filters/saved/",
                data={"name": "F6 Rename Original", "query_string": "q=Acoustic"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(resp.status_code, 201)
            fid = resp.json()["filter"]["id"]
        finally:
            client.close()

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

const chip = page.locator(`[data-preset-chip][data-filter-id="${payload.filterId}"]`);
await chip.locator(".preset-chip-action").click();
const input = chip.locator(".preset-rename-inline input");
await input.fill("F6 Renamed Persisted");
await Promise.all([
  page.waitForResponse((r) => r.url().includes(`/filters/saved/${payload.filterId}/edit/`) && r.status() === 200),
  chip.locator(".preset-rename-inline button", { hasText: "保存" }).click(),
]);

await page.reload({ waitUntil: "networkidle" });
const updatedCount = await page.locator(`[data-preset-chip][data-filter-id="${payload.filterId}"] a`, {
  hasText: "F6 Renamed Persisted",
}).count();
if (updatedCount !== 1) throw new Error("Renamed saved filter did not persist across reload");
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user_a.username,
                "password": DEFAULT_E2E_PASSWORD,
                "filterId": fid,
            },
        )

    def test_f6_t1_delete_saved_filter_removes_from_server_and_ui(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post(
                "/filters/saved/",
                data={"name": "F6 To Be Deleted", "query_string": "q=DeleteMe"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(resp.status_code, 201)
            fid = resp.json()["filter"]["id"]
        finally:
            client.close()

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

const chip = page.locator(`[data-preset-chip][data-filter-id="${payload.filterId}"]`);
await Promise.all([
  page.waitForResponse((r) => r.url().includes(`/filters/saved/${payload.filterId}/delete/`) && r.status() === 200),
  chip.locator('button[aria-label^="删除已存筛选"]').click(),
]);

await page.reload({ waitUntil: "networkidle" });
if ((await page.locator(`[data-preset-chip][data-filter-id="${payload.filterId}"]`).count()) !== 0) {
  throw new Error("Deleted saved filter reappeared after reload");
}
await ctx.close();

// Fresh Context B should also not see it
const ctxB = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const pageB = await ctxB.newPage();
await pageB.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await pageB.fill('input[name="username"]', payload.username);
await pageB.fill('input[name="password"]', payload.password);
await Promise.all([
  pageB.waitForURL((u) => !u.pathname.includes("/login/")),
  pageB.click('button[type="submit"]'),
]);
if ((await pageB.locator(`[data-preset-chip][data-filter-id="${payload.filterId}"]`).count()) !== 0) {
  throw new Error("Deleted saved filter still present in Context B");
}
await ctxB.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user_a.username,
                "password": DEFAULT_E2E_PASSWORD,
                "filterId": fid,
            },
        )

    def test_f6_t1_no_js_saved_filter_create_and_delete_roundtrip(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/?q=Optical`, { waitUntil: "load" });
await page.click("details.save-filter-disclosure summary");
await page.fill("#save-filter-name", "F6 NoJS Preset");
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click("details.save-filter-disclosure button[type='submit']"),
]);

await page.goto(`${payload.baseUrl}/filters/saved/`, { waitUntil: "load" });
if (!(await page.locator("main").textContent()).includes("F6 NoJS Preset")) {
  throw new Error("No-JS created saved filter missing on /filters/saved/");
}

const row = page.locator(".saved-filter-manage-row", { hasText: "F6 NoJS Preset" });
await row.locator("details.confirm-inline-fallback summary").click();
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  row.locator("form.inline-action-form button[type='submit']").click(),
]);
if ((await page.locator(".saved-filter-manage-list").count()) > 0 &&
    (await page.locator(".saved-filter-manage-list").textContent()).includes("F6 NoJS Preset")) {
  throw new Error("No-JS deleted saved filter still listed");
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user_a.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    # ------------------------------------------------------------------
    # Tier 2 (5)
    # ------------------------------------------------------------------

    def test_f6_t2_cross_user_saved_filter_isolation(self) -> None:
        client_a = self.server.make_client()
        client_b = self.server.make_client()
        try:
            client_a.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = client_a.post(
                "/filters/saved/",
                data={"name": "F6 Isolated Filter A", "query_string": "q=Optical"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(created.status_code, 201)
            fid = created.json()["filter"]["id"]

            client_b.login(self.user_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertNotIn("F6 Isolated Filter A", client_b.get("/").text)
            self.assertNotIn("F6 Isolated Filter A", client_b.get("/filters/saved/").text)
            self.assertEqual(
                client_b.post(
                    f"/filters/saved/{fid}/edit/",
                    data={"name": "Tamper"},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/filters/saved/",
                ).status_code,
                404,
            )
            self.assertEqual(
                client_b.post(
                    f"/filters/saved/{fid}/delete/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/filters/saved/",
                ).status_code,
                404,
            )
        finally:
            client_a.close()
            client_b.close()

    def test_f6_t2_anonymous_and_csrf_missing_rejected(self) -> None:
        anon = self.server.make_client()
        authed = self.server.make_client()
        try:
            for resp in (
                anon.get("/filters/saved/", allow_redirects=False),
                anon.post("/filters/saved/", data={"name": "x", "query_string": "q=x"}, allow_redirects=False),
            ):
                self.assertEqual(resp.status_code, 302)
                self.assertIn("/login/", resp.headers.get("Location", ""))

            authed.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = authed.post(
                "/filters/saved/",
                data={"name": "F6 CSRF Target", "query_string": "q=Optical"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(created.status_code, 201)
            fid = created.json()["filter"]["id"]

            self.assertEqual(
                authed.post(
                    "/filters/saved/", data={"name": "NoCSRF", "query_string": "q=1"}, omit_csrf=True
                ).status_code,
                403,
            )
            self.assertEqual(
                authed.post(f"/filters/saved/{fid}/edit/", data={"name": "NoCSRF"}, omit_csrf=True).status_code,
                403,
            )
            self.assertEqual(
                authed.post(f"/filters/saved/{fid}/delete/", data={}, omit_csrf=True).status_code,
                403,
            )
        finally:
            anon.close()
            authed.close()

    def test_f6_t2_saved_filter_network_offline_localstorage_degradation(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

// Abort all /filters/saved/** requests to simulate offline / API failure
await page.route("**/filters/saved/**", (route) => route.abort());

await page.goto(`${payload.baseUrl}/?q=Optical`, { waitUntil: "networkidle" });
await page.click("[data-save-preset]");
await page.waitForSelector("#save-filter-name");
await page.click('.save-filter-form button[type="submit"]');
await page.waitForSelector('[data-preset-chip][data-query*="q=Optical"]');

const lsState = await page.evaluate((userId) => ({
  scoped: localStorage.getItem(`teaminfo:saved-filters:u${userId}:home`),
  legacy: localStorage.getItem("teaminfo:saved-filters"),
}), payload.userId);
if (!lsState.scoped || !lsState.scoped.includes("q=Optical") || lsState.legacy !== null) {
  throw new Error(`Expected user-scoped localStorage fallback to retain preset and keep legacy null, got: ${JSON.stringify(lsState)}`);
}

await page.reload({ waitUntil: "networkidle" });
const persistedOffline = await page.locator('[data-preset-chip][data-query*="q=Optical"]').count();
if (persistedOffline < 1) {
  throw new Error("Offline localStorage preset disappeared after reload");
}
if (pageErrors.length) {
  throw new Error(`Unexpected pageerror during offline degradation: ${pageErrors.join("; ")}`);
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user_a.username,
                "password": DEFAULT_E2E_PASSWORD,
                "userId": self.user_a.pk,
            },
        )

    def test_f6_t2_saved_filter_duplicate_or_empty_query_rejected(self) -> None:
        from library.models import SavedFilter

        client = self.server.make_client()
        try:
            client.login(self.user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            empty_json = client.post(
                "/filters/saved/",
                data={"name": "EmptyQuery", "query_string": "   "},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(empty_json.status_code, 400)

            empty_html = client.post(
                "/filters/saved/",
                data={"name": "EmptyQuery", "query_string": "", "next": "/"},
                allow_redirects=True,
                csrf_from="/",
            )
            self.assertEqual(empty_html.status_code, 200)
            self.assertIn("筛选条件不能为空", empty_html.text)

            first = client.post(
                "/filters/saved/",
                data={"name": "F6 Unique Name", "query_string": "q=Optical"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(first.status_code, 201)

            dup_json = client.post(
                "/filters/saved/",
                data={"name": "F6 Unique Name", "query_string": "q=Acoustic"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(dup_json.status_code, 400)

            dup_html = client.post(
                "/filters/saved/",
                data={"name": "F6 Unique Name", "query_string": "q=Acoustic", "next": "/filters/saved/"},
                allow_redirects=True,
                csrf_from="/",
            )
            self.assertEqual(dup_html.status_code, 200)
            self.assertIn("已存在同名筛选组合", dup_html.text)

            # Quick mode updates existing identical query_string cleanly without duplicate
            quick1 = client.post(
                "/filters/saved/",
                data={"name": "QuickA", "query_string": "q=Optical&type=pdf", "mode": "quick"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(quick1.status_code, 201)
            quick2 = client.post(
                "/filters/saved/",
                data={"name": "QuickA", "query_string": "q=Optical&type=pdf", "mode": "quick"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(quick2.status_code, 200)
            self.assertEqual(
                SavedFilter.objects.filter(user=self.user_a, query_string="q=Optical&type=pdf").count(),
                1,
            )
        finally:
            client.close()

    def test_f6_t2_saved_filter_with_revoked_group_id_degrades_safely(self) -> None:
        rev_user = SeedFactory.create_user("f6_rev_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        rev_group = SeedFactory.create_group(
            "F6 被撤销组",
            members=[rev_user, self.user_a],
            created_by=self.user_a,
        )
        rev_folder = SeedFactory.create_folder(rev_group, "F6 撤销目录", created_by=self.user_a)
        SeedFactory.create_material_with_version(
            title="F6 Secret Revoked Material",
            uploaded_by=self.user_a,
            groups=[rev_group],
            folder=rev_folder,
            file_name="rev_f6.txt",
            file_bytes=make_text_bytes("secret"),
        )

        client = self.server.make_client()
        try:
            client.login(rev_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            saved = client.post(
                "/filters/saved/",
                data={"name": "RevokedGroupPreset", "query_string": f"group={rev_group.pk}&folder={rev_folder.pk}"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from="/",
            )
            self.assertEqual(saved.status_code, 201)
            qs = saved.json()["filter"]["query_string"]

            # Revoke rev_user membership from rev_group
            rev_group.members.remove(rev_user)

            resp = client.get(f"/?{qs}")
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("F6 Secret Revoked Material", resp.text)
            self.assertIn("所选文件夹不属于当前项目或已不可访问", resp.text)

            # Group-only query also degrades cleanly with 0 results and zero data leak
            resp_group_only = client.get(f"/?group={rev_group.pk}")
            self.assertEqual(resp_group_only.status_code, 200)
            self.assertNotIn("F6 Secret Revoked Material", resp_group_only.text)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
