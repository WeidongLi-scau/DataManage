from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings

from library.models import ArchiveGroup, Material, MaterialTextChunk, MaterialVersion, PersonalAccessToken
from library.services.search.passages import chunk_search_tokens, search_passages_page


@override_settings(MEILI_ENABLED=False)
class PassagePagingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("reader")
        cls.group = ArchiveGroup.objects.create(name="Papers")
        cls.group.members.add(cls.user)
        cls.paper = Material.objects.create(title="跨页校验", uploaded_by=cls.user)
        cls.paper.groups.add(cls.group)
        cls.version = MaterialVersion.objects.create(
            material=cls.paper, version_number=1, created_by=cls.user, status="ready"
        )
        cls.paper.current_version = cls.version
        cls.paper.save()
        rows = []
        start = 0
        for seq in range(600):
            text = "tactile " * (8 if 100 <= seq < 120 else 1) + f"例句编号{seq}。"
            rows.append(
                MaterialTextChunk(
                    version=cls.version,
                    seq=seq,
                    content=text,
                    search_tokens=chunk_search_tokens(text),
                    page_number=seq + 1,
                    char_start=start,
                    char_end=start + len(text),
                )
            )
            start += len(text) + 1
        MaterialTextChunk.objects.bulk_create(rows)

    def page(self, size, offset, query="tactile"):
        return search_passages_page(query, self.user, material_id=self.paper.pk, limit=size, offset=offset)

    def test_global_rank_total_and_tail(self):
        for size in (1, 20, 50, 100):
            for offset in (0, 20, 500, 599, 600, 700):
                with self.subTest(size=size, offset=offset):
                    page = self.page(size, offset)
                    self.assertEqual(page["total_items"], 600)
                    self.assertEqual(len(page["items"]), max(0, min(size, 600 - offset)))
        orders = []
        for size in (20, 100):
            order = [
                (item["version_id"], item["chunk_index"])
                for offset in range(0, 600, size)
                for item in self.page(size, offset)["items"]
            ]
            self.assertEqual(len(set(order)), 600)
            orders.append(order)
        self.assertEqual(*orders)
        if connection.vendor == "sqlite":
            self.assertEqual([seq for _, seq in orders[0][:20]], list(range(100, 120)))
        self.assertEqual(self.page(20, 0, "无匹配zz")["total_items"], 0)

    def test_single_letter_fallback_and_ties(self):
        # A single ASCII letter cannot produce a PostgreSQL tsquery.
        self.assertEqual(self.page(20, 500, "a")["total_items"], 600)
        self.assertEqual([r["chunk_index"] for r in self.page(20, 0, "a")["items"]], list(range(100, 120)))
        self.assertEqual([r["chunk_index"] for r in self.page(20, 20, "a")["items"]], list(range(20)))

    def test_current_version_and_membership(self):
        replacement = MaterialVersion.objects.create(
            material=self.paper,
            version_number=2,
            created_by=self.user,
            extracted_text="Tactile 光 U-Net C++ 无人机",
            status="ready",
            extension=".txt",
        )
        self.paper.current_version = replacement
        self.paper.save()
        for term in ("tactile", "光", "U-Net", "C++", "uav"):
            with self.subTest(term=term):
                page = self.page(20, 0, term)
                self.assertEqual(page["total_items"], 1)
                self.assertEqual(page["items"][0]["version_id"], replacement.pk)
                self.assertIsNone(page["items"][0]["page_number"])
        self.group.members.remove(self.user)
        self.assertEqual(self.page(20, 0)["total_items"], 0)
        self.assertEqual(
            search_passages_page("tactile", self.user, material_queryset=Material.objects.all())["total_items"], 0
        )

    def test_scoped_api_and_web_overflow(self):
        other = ArchiveGroup.objects.create(name="Other")
        other.members.add(self.user)
        obj = Material.objects.create(title="Other", uploaded_by=self.user)
        obj.groups.add(other)
        obj.current_version = MaterialVersion.objects.create(
            material=obj,
            version_number=1,
            created_by=self.user,
            extracted_text="tactile",
            status="ready",
            extension=".txt",
        )
        obj.save()
        _, token = PersonalAccessToken.create_token(
            user=self.user, name="read", scopes=["read"], allowed_groups=[self.group]
        )
        for page in (1, 2, 26, 30, 31):
            with self.subTest(page=page):
                result = self.client.get(
                    "/api/v1/search/passages/",
                    {"q": "tactile", "page": page, "page_size": 20},
                    HTTP_AUTHORIZATION=f"Bearer {token}",
                ).json()
                self.assertEqual(result["total_items"], 600)
                self.assertEqual(
                    result["pagination"],
                    dict(
                        page=page,
                        page_size=20,
                        total_items=600,
                        total_pages=30,
                        has_next=page < 30,
                        has_previous=page > 1,
                    ),
                )
                self.assertEqual(result["items"], self.page(20, 20 * (page - 1))["items"])
        self.client.force_login(self.user)
        web = self.client.get("/", {"view": "passages", "q": "tactile", "page": 100})
        self.assertEqual(web.context["page_obj"].number, 31)
        self.assertEqual(web.context["page_obj"].paginator.count, 601)
        self.assertContains(web, 'class="search-hl"')

    def test_six_sources_verbatim_and_query_bound(self):
        from django.test.utils import CaptureQueriesContext

        from library.permissions import accessible_materials
        from library.services.evidence import collect

        selected = [self.paper]
        for n in range(5):
            obj = Material.objects.create(title=f"Other {n}", uploaded_by=self.user)
            obj.groups.add(self.group)
            obj.current_version = MaterialVersion.objects.create(
                material=obj,
                version_number=1,
                created_by=self.user,
                status="ready",
                extension=".txt",
                extracted_text=f"Tactile   result {n}.\nCalibration done.",
            )
            obj.save()
            selected.append(obj)
        scope = accessible_materials(self.user)
        for size in (1, 3, 6):
            with self.subTest(size=size), CaptureQueriesContext(connection) as queries:
                rows, _ = collect(self.user, "tactile", "general", selected[:size], scope)
                self.assertEqual({r["material_id"] for r in rows}, {obj.pk for obj in selected[:size]})
                self.assertLessEqual(len(queries), 5)
        for row in rows:
            chunk = MaterialTextChunk.objects.get(version_id=row["version_id"], seq=row["chunk_index"])
            self.assertIn(row["sentence"], chunk.content)
        self.client.force_login(self.user)
        path = "/research/evidence/"
        response = self.client.get(path, {"question": "tactile", "material": selected[1].pk})
        self.assertContains(response, "复制摘录与出处")
        self.assertContains(response, "页码未知")
        for question, reason in (("unlisted", "未匹配到段落"), ("tactile", "未选出符合主题的原句")):
            response = self.client.get(path, {"question": question, "material": selected[1].pk, "topic": "limitations"})
            self.assertContains(response, reason)
