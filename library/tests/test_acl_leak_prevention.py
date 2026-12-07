import csv
import io
from pathlib import Path
import tempfile
from unittest.mock import patch
from xml.etree import ElementTree
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.template import Context, RequestContext, Template
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialCollection,
    PublicationMetadata,
    RecentMaterialAccess,
    StarredMaterial,
    UserAccountState,
)
from ..permissions import (
    managed_group_id_set,
    visible_collection_groups,
    visible_collection_id_set,
    visible_group_id_set,
    visible_material_collections,
    visible_material_groups,
)
from ..services.exports import export_response, publication_row
from ..services.uploads import create_version


def _make_user(username: str, *, is_staff: bool = False, is_superuser: bool = False):
    user_model = get_user_model()
    if is_superuser:
        user = user_model.objects.create_superuser(username=username, email="", password="Safe-Test-Password!2026")
    else:
        user = user_model.objects.create_user(
            username=username,
            email="",
            password="Safe-Test-Password!2026",
            is_staff=is_staff,
        )
    UserAccountState.objects.update_or_create(user=user, defaults={"must_change_password": False})
    return user


class MultiGroupAclLeakPreventionTests(TestCase):
    """Regression suite covering all 9 multi-group/cross-group ACL leak surfaces and zero N+1 behavior."""

    @classmethod
    def setUpTestData(cls):
        cls.staff = _make_user("acl_staff", is_staff=True)
        cls.outsider = _make_user("acl_outsider")
        cls.mgr = _make_user("acl_mgr")

        cls.public_group = ArchiveGroup.objects.create(name="公共资料", is_public=True, is_active=True)
        cls.managed_group = ArchiveGroup.objects.create(name="受管科研组", is_public=False, is_active=True)
        cls.managed_group.members.add(cls.mgr)
        cls.managed_group.managers.add(cls.mgr)

        cls.secret_group = ArchiveGroup.objects.create(name="绝密私有组_LEAK_GUARD", is_public=False, is_active=True)
        cls.inactive_group = ArchiveGroup.objects.create(name="停用分组_LEAK_GUARD", is_public=False, is_active=False)

        cls.col_pub = MaterialCollection.objects.create(name="公开专题合集", created_by=cls.staff, is_active=True)
        cls.col_pub.groups.add(cls.public_group)

        cls.col_cross = MaterialCollection.objects.create(name="跨组研究合集", created_by=cls.staff, is_active=True)
        cls.col_cross.groups.add(cls.managed_group, cls.secret_group, cls.inactive_group)

        cls.col_secret = MaterialCollection.objects.create(
            name="绝密合集_LEAK_GUARD", created_by=cls.staff, is_active=True
        )
        cls.col_secret.groups.add(cls.secret_group)

        cls.col_inactive = MaterialCollection.objects.create(
            name="停用合集_LEAK_GUARD", created_by=cls.staff, is_active=False
        )
        cls.col_inactive.groups.add(cls.public_group)

        cls.secret_folder = Folder.objects.create(
            group=cls.secret_group,
            name="绝密目录_LEAK_GUARD",
            created_by=cls.staff,
        )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        settings = override_settings(MEDIA_ROOT=Path(self.temp.name), MEILI_ENABLED=False)
        settings.enable()
        self.addCleanup(settings.disable)

    def _create_cross_group_publication(self, title="跨组共享成果"):
        mat = Material.objects.create(
            title=title,
            description="用于验证跨组权限展示隔离的成果记录。",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.secret_folder,
            uploaded_by=self.staff,
        )
        mat.groups.add(self.public_group, self.secret_group, self.inactive_group)
        mat.collections.add(self.col_pub, self.col_cross, self.col_secret, self.col_inactive)
        PublicationMetadata.objects.create(
            material=mat,
            authors="Li, Wei",
            publication_year=2025,
            journal_name="ACL Guard Journal",
            doi="10.1000/acl-guard",
        )
        version = create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile("cross_pub.txt", b"cross group publication payload"),
            user=self.staff,
            version_number=1,
        )
        mat.current_version = version
        mat.save(update_fields=["current_version"])
        return mat

    def test_permission_helpers_and_template_tags_filter_and_cache(self):
        mat = self._create_cross_group_publication()
        self.assertEqual(visible_group_id_set(None), set())
        self.assertEqual(visible_collection_id_set(None), set())
        self.assertEqual(managed_group_id_set(None), set())

        self.assertIsNone(visible_group_id_set(self.staff))
        self.assertIsNone(visible_collection_id_set(self.staff))
        self.assertIsNone(managed_group_id_set(self.staff))

        self.assertEqual(visible_group_id_set(self.outsider), {self.public_group.pk})
        self.assertEqual(visible_collection_id_set(self.outsider), {self.col_pub.pk})
        self.assertEqual(managed_group_id_set(self.outsider), set())
        self.assertEqual(managed_group_id_set(self.mgr), {self.managed_group.pk})

        self.assertEqual(
            [g.name for g in visible_material_groups(self.outsider, mat)],
            ["公共资料"],
        )
        self.assertEqual(
            [c.name for c in visible_material_collections(self.outsider, mat)],
            ["公开专题合集"],
        )
        self.assertEqual(
            [g.name for g in visible_material_groups(self.staff, mat)],
            ["公共资料", "绝密私有组_LEAK_GUARD"],
        )
        self.assertEqual(
            [c.name for c in visible_material_collections(self.staff, mat)],
            ["公开专题合集", "绝密合集_LEAK_GUARD", "跨组研究合集"],
        )
        self.assertEqual(
            [g.name for g in visible_collection_groups(self.mgr, self.col_cross)],
            ["受管科研组"],
        )

        # Standalone publication_row() without user preserves direct helper compatibility,
        # while export_response(..., user=...) filters strictly.
        self.assertIn("绝密私有组_LEAK_GUARD", publication_row(mat)[-1])
        resp = export_response([mat], "csv", user=self.outsider)
        csv_rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
        self.assertEqual(csv_rows[0][-1], "项目组")
        self.assertEqual(csv_rows[1][-1], "公共资料")

        # Template tags cache in render_context and omit private names across multiple items.
        mat2 = self._create_cross_group_publication(title="跨组共享成果二")
        tpl = Template(
            "{% load library_extras %}"
            "{% for m in items %}{% visible_groups m as gs %}{% for g in gs %}[{{ g.name }}]{% endfor %}"
            "{% visible_collections m as cs %}{% for c in cs %}<{{ c.name }}>{% endfor %}{% endfor %}"
        )
        request = RequestFactory().get("/")
        request.user = self.outsider
        ctx = RequestContext(request, {"items": [mat, mat2]})
        with CaptureQueriesContext(connection) as queries:
            rendered = tpl.render(ctx)
        self.assertIn("[公共资料]", rendered)
        self.assertIn("<公开专题合集>", rendered)
        self.assertNotIn("绝密私有组_LEAK_GUARD", rendered)
        self.assertNotIn("停用分组_LEAK_GUARD", rendered)
        self.assertNotIn("跨组研究合集", rendered)
        self.assertNotIn("绝密合集_LEAK_GUARD", rendered)
        self.assertNotIn("停用合集_LEAK_GUARD", rendered)
        self.assertLessEqual(len(queries), 6)

        # Plain Context without request gracefully yields empty lists without crashing.
        empty_rendered = tpl.render(Context({"items": [mat]}))
        self.assertEqual(empty_rendered, "")

    def test_outsider_never_sees_private_or_inactive_groups_collections_in_web_ui_and_exports(self):
        mat = self._create_cross_group_publication()
        StarredMaterial.objects.create(user=self.outsider, material=mat)
        RecentMaterialAccess.objects.create(user=self.staff, material=mat)
        RecentMaterialAccess.objects.create(user=self.outsider, material=mat)

        self.client.force_login(self.outsider)
        forbidden = (
            "绝密私有组_LEAK_GUARD",
            "停用分组_LEAK_GUARD",
            "绝密目录_LEAK_GUARD",
            "绝密合集_LEAK_GUARD",
            "停用合集_LEAK_GUARD",
        )

        # Site 1: home.html (both default list and ?q= query)
        for params in ({}, {"q": "跨组共享成果"}):
            resp = self.client.get(reverse("home"), params)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, mat.title)
            self.assertContains(resp, "公共资料")
            for term in forbidden:
                self.assertNotContains(resp, term)

        # Site 2: detail.html (groups and collections)
        detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "公共资料")
        self.assertContains(detail_resp, "公开专题合集")
        for term in (*forbidden, "跨组研究合集"):
            self.assertNotContains(detail_resp, term)

        # Site 3: workspace_starred.html
        starred_resp = self.client.get(reverse("workspace_starred"))
        self.assertEqual(starred_resp.status_code, 200)
        self.assertContains(starred_resp, mat.title)
        self.assertContains(starred_resp, "公共资料")
        for term in forbidden:
            self.assertNotContains(starred_resp, term)

        # Site 4: workspace_recent.html (all and team tab: team accesses + team updates)
        for params in ({}, {"tab": "team"}):
            recent_resp = self.client.get(reverse("workspace_recent"), params)
            self.assertEqual(recent_resp.status_code, 200)
            self.assertContains(recent_resp, mat.title)
            self.assertContains(recent_resp, "公共资料")
            for term in forbidden:
                self.assertNotContains(recent_resp, term)

        # Site 5: bulk_materials.html
        bulk_resp = self.client.post(reverse("bulk_materials"), {"materials": [mat.pk]})
        self.assertEqual(bulk_resp.status_code, 200)
        self.assertContains(bulk_resp, mat.title)
        self.assertContains(bulk_resp, "公共资料")
        for term in forbidden:
            self.assertNotContains(bulk_resp, term)

        # Site 6: publications CSV / XLSX / BibTeX exports
        csv_resp = self.client.get(reverse("publications"), {"format": "csv"})
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.content.decode("utf-8-sig")
        csv_rows = list(csv.reader(io.StringIO(csv_text)))
        self.assertEqual(len(csv_rows), 2)
        self.assertEqual(csv_rows[1][0], mat.title)
        self.assertEqual(csv_rows[0][-1], "项目组")
        self.assertEqual(csv_rows[1][-1], "公共资料")
        self.assertNotIn("绝密私有组_LEAK_GUARD", csv_text)
        self.assertNotIn("停用分组_LEAK_GUARD", csv_text)

        xlsx_resp = self.client.get(reverse("publications"), {"format": "xlsx"})
        self.assertEqual(xlsx_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.content)) as archive:
            sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
            sheet_text = " ".join(sheet.itertext())
        self.assertIn(mat.title, sheet_text)
        self.assertIn("公共资料", sheet_text)
        self.assertNotIn("绝密私有组_LEAK_GUARD", sheet_text)
        self.assertNotIn("停用分组_LEAK_GUARD", sheet_text)

        bib_resp = self.client.get(reverse("publications"), {"format": "bib"})
        self.assertEqual(bib_resp.status_code, 200)
        bib_text = bib_resp.content.decode("utf-8")
        self.assertIn(mat.title, bib_text)
        self.assertNotIn("绝密私有组_LEAK_GUARD", bib_text)

        # Site 9: home ?group= / ?collection= inference prevention (ORM & Meilisearch paths)
        for params in (
            {"group": self.secret_group.pk},
            {"group": self.inactive_group.pk},
            {"group": 999999},
            {"collection": self.col_secret.pk},
            {"collection": self.col_cross.pk},
            {"collection": self.col_inactive.pk},
            {"collection": 999999},
        ):
            probe = self.client.get(reverse("home"), params)
            self.assertEqual(probe.status_code, 200)
            self.assertEqual(probe.context["page_obj"].paginator.count, 0)
            self.assertNotContains(probe, mat.title)
            for term in forbidden:
                self.assertNotContains(probe, term)

        with patch("library.views.search._call_search_materials") as mock_search:
            probe_q = self.client.get(reverse("home"), {"q": "跨组共享成果", "group": self.secret_group.pk})
            self.assertEqual(probe_q.status_code, 200)
            self.assertEqual(probe_q.context["page_obj"].paginator.count, 0)
            mock_search.assert_not_called()

            probe_col = self.client.get(reverse("home"), {"q": "跨组共享成果", "collection": self.col_secret.pk})
            self.assertEqual(probe_col.status_code, 200)
            self.assertEqual(probe_col.context["page_obj"].paginator.count, 0)
            mock_search.assert_not_called()

    def test_manager_collections_hides_unmanaged_groups_and_blocks_q_search_inference(self):
        self.client.force_login(self.mgr)

        # Site 7: manage_collections.html table hides unmanaged & inactive groups
        resp = self.client.get(reverse("manage_collections"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.col_cross.name)
        self.assertContains(resp, "受管科研组")
        self.assertNotContains(resp, "绝密私有组_LEAK_GUARD")
        self.assertNotContains(resp, "停用分组_LEAK_GUARD")

        # Site 8: ?q= search cannot infer unmanaged group membership via col_group_match
        leak_q = self.client.get(reverse("manage_collections"), {"q": "绝密私有组_LEAK_GUARD"})
        self.assertEqual(leak_q.status_code, 200)
        self.assertNotContains(leak_q, self.col_cross.name)
        self.assertEqual(leak_q.context["page_obj"].paginator.count, 0)

        inactive_q = self.client.get(reverse("manage_collections"), {"q": "停用分组_LEAK_GUARD"})
        self.assertEqual(inactive_q.status_code, 200)
        self.assertNotContains(inactive_q, self.col_cross.name)
        self.assertEqual(inactive_q.context["page_obj"].paginator.count, 0)

        valid_q = self.client.get(reverse("manage_collections"), {"q": "受管科研组"})
        self.assertEqual(valid_q.status_code, 200)
        self.assertContains(valid_q, self.col_cross.name)

        # Partial manager editing cross-group collection still preserves unmanaged groups
        edit_resp = self.client.post(
            reverse("edit_collection", args=[self.col_cross.pk]),
            {"name": self.col_cross.name, "description": "updated", "groups": [self.managed_group.pk]},
        )
        self.assertEqual(edit_resp.status_code, 302)
        self.col_cross.refresh_from_db()
        self.assertIn(self.secret_group, self.col_cross.groups.all())

    def test_staff_sees_active_groups_and_zero_n_plus_one_queries(self):
        items = [self._create_cross_group_publication(title=f"多组论文_{idx:02d}") for idx in range(12)]
        for item in items:
            StarredMaterial.objects.create(user=self.outsider, material=item)
            RecentMaterialAccess.objects.create(user=self.staff, material=item)
        for idx in range(12):
            col = MaterialCollection.objects.create(name=f"跨组集合_{idx:02d}", created_by=self.staff, is_active=True)
            col.groups.add(self.managed_group, self.secret_group)

        # Staff sees active groups and active collections, never inactive_group/col_inactive
        self.client.force_login(self.staff)
        home_staff = self.client.get(reverse("home"))
        self.assertEqual(home_staff.status_code, 200)
        self.assertContains(home_staff, "公共资料")
        self.assertContains(home_staff, "绝密私有组_LEAK_GUARD")
        self.assertNotContains(home_staff, "停用分组_LEAK_GUARD")

        detail_staff = self.client.get(reverse("material_detail", args=[items[0].pk]))
        self.assertEqual(detail_staff.status_code, 200)
        self.assertContains(detail_staff, "绝密私有组_LEAK_GUARD")
        self.assertContains(detail_staff, "绝密合集_LEAK_GUARD")
        self.assertNotContains(detail_staff, "停用分组_LEAK_GUARD")
        self.assertNotContains(detail_staff, "停用合集_LEAK_GUARD")

        csv_staff = self.client.get(reverse("publications"), {"format": "csv"})
        csv_staff_rows = list(csv.reader(io.StringIO(csv_staff.content.decode("utf-8-sig"))))
        self.assertEqual(csv_staff_rows[1][-1], "公共资料、绝密私有组_LEAK_GUARD")

        # Outsider query counts must stay O(1) (no N+1 across 12 items)
        self.client.force_login(self.outsider)
        with CaptureQueriesContext(connection) as home_q:
            r_home = self.client.get(reverse("home"))
        self.assertEqual(r_home.status_code, 200)
        self.assertLessEqual(len(home_q), 16, msg=f"home queries={len(home_q)}")

        with CaptureQueriesContext(connection) as starred_q:
            r_starred = self.client.get(reverse("workspace_starred"))
        self.assertEqual(r_starred.status_code, 200)
        self.assertLessEqual(len(starred_q), 12, msg=f"workspace_starred queries={len(starred_q)}")

        with CaptureQueriesContext(connection) as recent_q:
            r_recent = self.client.get(reverse("workspace_recent"), {"tab": "team"})
        self.assertEqual(r_recent.status_code, 200)
        self.assertLessEqual(len(recent_q), 12, msg=f"workspace_recent queries={len(recent_q)}")

        with CaptureQueriesContext(connection) as export_q:
            r_export = self.client.get(reverse("publications"), {"format": "csv"})
        self.assertEqual(r_export.status_code, 200)
        self.assertLessEqual(len(export_q), 10, msg=f"publications csv export queries={len(export_q)}")

        self.client.force_login(self.mgr)
        with CaptureQueriesContext(connection) as col_q:
            r_col = self.client.get(reverse("manage_collections"))
        self.assertEqual(r_col.status_code, 200)
        self.assertLessEqual(len(col_q), 10, msg=f"manage_collections queries={len(col_q)}")
