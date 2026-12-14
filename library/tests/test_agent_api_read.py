from datetime import date, timedelta
import json
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.api.auth import agent_method_dispatch, api_json_response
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
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    UserAccountState,
)
from library.views._helpers import _version_token

User = get_user_model()


def _create_verified_user(username: str, *, is_staff=False, is_superuser=False, first_name="", last_name=""):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
        first_name=first_name,
        last_name=last_name,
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
    document_date: date | None = None,
    filename: str = "sample.txt",
    content: bytes = b"hello world",
    extension: str = ".txt",
    extracted_text: str = "hello world",
    status: str = MaterialVersion.Status.READY,
):
    material = Material.objects.create(
        title=title,
        folder=folder,
        category=category,
        tags=tags,
        record_type=record_type,
        document_date=document_date,
        uploaded_by=uploaded_by,
    )
    material.groups.set(groups)
    if collections:
        material.collections.set(collections)
    version = MaterialVersion.objects.create(
        material=material,
        version_number=1,
        original_file=SimpleUploadedFile(filename, content),
        original_name=filename,
        extension=extension,
        content_type="text/plain",
        file_size=len(content),
        sha256="a" * 64,
        extracted_text=extracted_text,
        status=status,
        created_by=uploaded_by,
    )
    material.current_version = version
    material.save(update_fields=["current_version"])
    return material, version


class AgentAPIErrorFallbackAndDispatchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _create_verified_user("fallback_user")
        self.read_tok, self.read_raw = PersonalAccessToken.create_token(user=self.user, name="Read", scopes=["read"])
        self.write_tok, self.write_raw = PersonalAccessToken.create_token(
            user=self.user, name="Write", scopes=["write"]
        )

    def _assert_json_envelope(self, response, expected_status: int, expected_code: str):
        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(response["Content-Type"].split(";")[0].strip(), "application/json")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        body = response.json()
        self.assertEqual(body["error"]["code"], expected_code)
        self.assertIn("message", body["error"])
        self.assertIn("details", body["error"])
        return body

    def test_unknown_api_routes_return_json_404_under_debug_true_and_false(self):
        for debug_flag in (False, True):
            with self.subTest(debug=debug_flag), override_settings(DEBUG=debug_flag, ALLOWED_HOSTS=["testserver"]):
                for path in ("/api/v1/does-not-exist/", "/api/v1/does-not-exist"):
                    resp_get = self.client.get(path, HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
                    self._assert_json_envelope(resp_get, 404, "NOT_FOUND")
                    resp_post = self.client.post(path, HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
                    self._assert_json_envelope(resp_post, 404, "NOT_FOUND")
                    # Write-only token gets 404 (not 403) on nonexistent paths
                    resp_write = self.client.get(path, HTTP_AUTHORIZATION=f"Bearer {self.write_raw}")
                    self._assert_json_envelope(resp_write, 404, "NOT_FOUND")

    def test_unauthenticated_unknown_routes_and_no_slash_root_never_leak_oracle_or_html(self):
        for debug_flag in (False, True):
            with self.subTest(debug=debug_flag), override_settings(DEBUG=debug_flag, ALLOWED_HOSTS=["testserver"]):
                client = Client(raise_request_exception=False)
                for path in ("/api/v1/does-not-exist/", "/api/v1/unknown/", "/api/v1/me", "/api/v1"):
                    self._assert_json_envelope(client.get(path), 401, "AUTH_INVALID")
                    self._assert_json_envelope(client.post(path), 401, "AUTH_INVALID")

                # Authenticated GET/POST /api/v1 (no trailing slash) -> JSON 404 (never HTML 301/500)
                self._assert_json_envelope(
                    client.get("/api/v1", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}"),
                    404,
                    "NOT_FOUND",
                )
                self._assert_json_envelope(
                    client.post("/api/v1", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}"),
                    404,
                    "NOT_FOUND",
                )

        # Authenticated unknown route probing is still rate-limited
        cache.clear()
        with override_settings(AGENT_API_RATE_LIMIT=1, AGENT_API_RATE_WINDOW_SECONDS=60):
            with patch("library.api.auth.time.time", return_value=1_700_000_000.0):
                first = self.client.get("/api/v1/unknown/", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
                self._assert_json_envelope(first, 404, "NOT_FOUND")
                second = self.client.get("/api/v1/unknown/", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
                self._assert_json_envelope(second, 429, "RATE_LIMITED")
                self.assertIn("Retry-After", second)
            with patch("library.api.auth.time.time", return_value=1_700_000_061.0):
                third = self.client.get("/api/v1/unknown/", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
                self._assert_json_envelope(third, 404, "NOT_FOUND")

    def test_method_not_allowed_returns_json_405_with_allow_header_after_auth(self):
        me_url = reverse("agent_api:me")
        # Unauthenticated POST still returns 401 AUTH_INVALID (no method oracle)
        unauth_resp = self.client.post(me_url)
        self._assert_json_envelope(unauth_resp, 401, "AUTH_INVALID")

        # Authenticated disallowed method returns 405 METHOD_NOT_ALLOWED + Allow
        for debug_flag in (False, True):
            with self.subTest(debug=debug_flag), override_settings(DEBUG=debug_flag, ALLOWED_HOSTS=["testserver"]):
                resp = self.client.post(me_url, HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
                body = self._assert_json_envelope(resp, 405, "METHOD_NOT_ALLOWED")
                self.assertEqual(resp["Allow"], "GET, HEAD")
                self.assertEqual(body["error"]["details"]["allowed_methods"], ["GET", "HEAD"])

        # HEAD on GET endpoint succeeds
        head_resp = self.client.head(me_url, HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
        self.assertEqual(head_resp.status_code, 200)
        self.assertEqual(head_resp["Cache-Control"], "private, no-store")

    def test_middleware_converts_view_exceptions_to_json_under_debug_true_and_false(self):
        cap_url = reverse("agent_api:capabilities")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.read_raw}"}
        for debug_flag in (False, True):
            with self.subTest(debug=debug_flag), override_settings(DEBUG=debug_flag, ALLOWED_HOSTS=["testserver"]):
                client = Client(raise_request_exception=False)
                with patch("library.api.views_discovery.getattr", side_effect=Http404("missing")):
                    resp_404 = client.get(cap_url, **headers)
                self._assert_json_envelope(resp_404, 404, "NOT_FOUND")

                with patch("library.api.views_discovery.getattr", side_effect=PermissionDenied("nope")):
                    resp_403 = client.get(cap_url, **headers)
                self._assert_json_envelope(resp_403, 403, "PERMISSION_DENIED")

                with patch("library.api.views_discovery.getattr", side_effect=RuntimeError("boom")):
                    resp_500 = client.get(cap_url, **headers)
                self._assert_json_envelope(resp_500, 500, "INTERNAL_ERROR")

    def test_agent_method_dispatch_metadata_and_validation(self):
        def ok_get(request):
            return api_json_response({"method": "GET"})

        def ok_post(request):
            return api_json_response({"method": "POST"})

        view = agent_method_dispatch({"GET": ("read", ok_get), "POST": ("write", ok_post)})
        self.assertEqual(view._agent_methods, {"GET": "read", "POST": "write"})

        rf = RequestFactory()
        req_post = rf.post("/api/v1/test/", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
        resp_forbidden = view(req_post)
        self.assertEqual(resp_forbidden.status_code, 403)
        self.assertEqual(json.loads(resp_forbidden.content.decode("utf-8"))["error"]["code"], "SCOPE_INSUFFICIENT")

        req_post_ok = rf.post("/api/v1/test/", HTTP_AUTHORIZATION=f"Bearer {self.write_raw}")
        resp_ok = view(req_post_ok)
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(json.loads(resp_ok.content.decode("utf-8"))["method"], "POST")

        with self.assertRaises(ValueError):
            agent_method_dispatch({})
        with self.assertRaises(ValueError):
            agent_method_dispatch({"GET": ("admin", ok_get)})
        with self.assertRaises(ValueError):
            agent_method_dispatch({"BREW": ("read", ok_get)})


class AgentAPIDiscoveryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _create_verified_user("disc_user", first_name="Alice", last_name="Chen")
        self.read_tok, self.read_raw = PersonalAccessToken.create_token(
            user=self.user, name="DiscRead", scopes=["read"]
        )
        self.write_only_tok, self.write_only_raw = PersonalAccessToken.create_token(
            user=self.user, name="DiscWrite", scopes=["write"]
        )
        self.pub_group = ArchiveGroup.objects.create(name="Public Lab", is_public=True, is_active=True)
        self.member_group = ArchiveGroup.objects.create(name="Team Alpha", is_public=False, is_active=True)
        self.private_group = ArchiveGroup.objects.create(name="Secret Beta", is_public=False, is_active=True)
        self.member_group.members.add(self.user)

        self.cat_active = MaterialCategory.objects.create(name="Datasets", is_active=True)
        MaterialCategory.objects.create(name="ArchivedCat", is_active=False)

        self.journal_active = Journal.objects.create(name="Nature", abbreviation="Nature", is_active=True)
        Journal.objects.create(name="Retired Journal", abbreviation="RJ", is_active=False)

        self.col_visible = MaterialCollection.objects.create(
            name="Shared Collection", created_by=self.user, is_active=True
        )
        self.col_visible.groups.add(self.member_group, self.private_group)

        self.col_hidden = MaterialCollection.objects.create(
            name="Private Collection", created_by=self.user, is_active=True
        )
        self.col_hidden.groups.add(self.private_group)

    def test_capabilities_reflects_live_settings_and_enforces_read_scope(self):
        url = reverse("agent_api:capabilities")
        forbidden = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {self.write_only_raw}")
        self.assertEqual(forbidden.status_code, 403)

        with override_settings(
            TEAMINFO_SERVER_VERSION="2.3.4",
            TEAMINFO_SKILL_VERSION="1.2.0",
            TEAMINFO_MIN_SKILL_VERSION="1.0.5",
            MAX_UPLOAD_SIZE=123456,
            AGENT_API_MAX_TEXT_SLICE=8192,
            MEILI_ENABLED=True,
            NGINX_X_ACCEL_REDIRECT_PREFIX="/protected-files",
        ):
            resp = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["api_version"], "v1")
        self.assertEqual(data["server_version"], "2.3.4")
        self.assertEqual(data["skill_version"], "1.2.0")
        self.assertEqual(data["min_skill_version"], "1.0.5")
        self.assertTrue(data["meili_enabled"])
        self.assertEqual(data["limits"]["max_upload_size"], 123456)
        self.assertEqual(data["limits"]["max_text_slice_limit"], 8192)
        self.assertEqual(data["limits"]["extracted_text_max_chars"], 1_000_000)
        self.assertTrue(data["features"]["meilisearch_enabled"])
        self.assertTrue(data["features"]["x_accel_redirect_enabled"])
        self.assertTrue(data["features"]["soft_delete_only"])
        self.assertFalse(data["features"]["hard_purge_exposed"])
        self.assertIn(".pdf", data["supported_formats"]["previewable_extensions"])
        self.assertEqual(data["scopes"], ["read", "write", "delete"])
        self.assertEqual(data["citation_formats"], ["bibtex", "gbt7714", "apa", "ris", "csljson", "ieee"])

    def test_me_returns_accessible_groups_collections_categories_and_journals(self):
        resp = self.client.get(reverse("agent_api:me"), HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["user"]["username"], "disc_user")
        self.assertEqual({g["name"] for g in data["accessible_groups"]}, {"Public Lab", "Team Alpha"})
        self.assertEqual([c["name"] for c in data["accessible_collections"]], ["Shared Collection"])
        # Private group ID must be stripped from Shared Collection's group_ids
        self.assertEqual(data["accessible_collections"][0]["group_ids"], [self.member_group.pk])
        self.assertEqual([c["name"] for c in data["categories"]], ["Datasets"])
        self.assertEqual([j["name"] for j in data["journals"]], ["Nature"])

    def test_me_admin_excludes_inactive_group_ids_from_collections(self):
        admin = _create_verified_user("disc_admin", is_staff=True)
        _, admin_raw = PersonalAccessToken.create_token(user=admin, name="AdminRead", scopes=["read"])
        inactive_group = ArchiveGroup.objects.create(name="Retired Lab", is_public=False, is_active=False)
        self.col_visible.groups.add(inactive_group)

        resp = self.client.get(reverse("agent_api:me"), HTTP_AUTHORIZATION=f"Bearer {admin_raw}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        group_ids = {g["id"] for g in data["accessible_groups"]}
        self.assertNotIn(inactive_group.pk, group_ids)
        shared_col = next(c for c in data["accessible_collections"] if c["id"] == self.col_visible.pk)
        self.assertNotIn(inactive_group.pk, shared_col["group_ids"])
        self.assertEqual(set(shared_col["group_ids"]), {self.member_group.pk, self.private_group.pk})


class AgentAPIMaterialsSearchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.tmp_dir.name, MEILI_ENABLED=False)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.member = _create_verified_user("search_member")
        self.outsider = _create_verified_user("search_outsider")
        _, self.member_raw = PersonalAccessToken.create_token(user=self.member, name="M", scopes=["read"])
        _, self.outsider_raw = PersonalAccessToken.create_token(user=self.outsider, name="O", scopes=["read"])

        self.group_pub = ArchiveGroup.objects.create(name="Public", is_public=True, is_active=True)
        self.group_priv = ArchiveGroup.objects.create(name="Private", is_public=False, is_active=True)
        self.group_priv.members.add(self.member)

        self.cat_code = MaterialCategory.objects.create(name="Code", is_active=True)
        self.col_pub = MaterialCollection.objects.create(name="OpenCol", created_by=self.member, is_active=True)
        self.col_pub.groups.add(self.group_pub)
        self.col_priv = MaterialCollection.objects.create(name="PrivCol", created_by=self.member, is_active=True)
        self.col_priv.groups.add(self.group_priv)
        self.col_inactive = MaterialCollection.objects.create(
            name="InactiveCol", created_by=self.member, is_active=False
        )
        self.col_inactive.groups.add(self.group_pub)

        self.folder_root = Folder.objects.create(group=self.group_pub, name="Root", created_by=self.member)
        self.folder_child = Folder.objects.create(
            group=self.group_pub, parent=self.folder_root, name="Child", created_by=self.member
        )
        self.folder_priv = Folder.objects.create(group=self.group_priv, name="SecretFolder", created_by=self.member)
        self.folder_deleted = Folder.objects.create(
            group=self.group_pub, name="DeletedFolder", created_by=self.member, deleted_at=timezone.now()
        )

        self.m_root, _ = _make_material(
            title="Alpha Root Note",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_root,
            category=self.cat_code,
            collections=[self.col_pub, self.col_inactive],
            tags="ml, notes",
            document_date=date(2024, 3, 1),
            filename="alpha.md",
            extension=".md",
            extracted_text="Alpha gradient descent overview",
        )
        self.m_child, _ = _make_material(
            title="Beta Child Paper",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_child,
            record_type=Material.RecordType.PUBLICATION,
            tags="html, web",
            document_date=date(2025, 1, 15),
            filename="beta.pdf",
            extension=".pdf",
            extracted_text="Beta transformer architecture",
        )
        PublicationMetadata.objects.create(
            material=self.m_child,
            authors="Jane Doe and Bob Smith",
            publication_year=2025,
            publication_date=date(2025, 1, 15),
            journal_name="ICML",
            volume="42",
            issue="1",
            pages="10--20",
            doi="10.1000/beta",
        )
        self.m_shared_cross, _ = _make_material(
            title="Cross Group Shared",
            uploaded_by=self.member,
            groups=[self.group_pub, self.group_priv],
            folder=self.folder_priv,
            collections=[self.col_pub, self.col_priv],
            tags="ml",
            filename="cross.txt",
            extracted_text="Cross group shared content",
        )
        self.m_priv_only, _ = _make_material(
            title="Secret Lab Only",
            uploaded_by=self.member,
            groups=[self.group_priv],
            folder=self.folder_priv,
            filename="secret.txt",
            extracted_text="Confidential data",
        )
        self.m_deleted, _ = _make_material(
            title="Deleted Item",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_root,
        )
        self.m_deleted.deleted_at = timezone.now()
        self.m_deleted.save(update_fields=["deleted_at"])

        self.m_in_deleted_folder, _ = _make_material(
            title="In Deleted Folder",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_deleted,
        )

        StarredMaterial.objects.create(user=self.outsider, material=self.m_root)

    def test_materials_filters_recursive_starred_tags_and_privacy_concealment(self):
        url = reverse("agent_api:materials_list")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}

        # Outsider sees public + shared_cross, never private-only or soft-deleted
        resp = self.client.get(url, **headers)
        self.assertEqual(resp.status_code, 200)
        titles = {item["title"] for item in resp.json()["items"]}
        self.assertEqual(titles, {"Alpha Root Note", "Beta Child Paper", "Cross Group Shared"})

        # Cross-group privacy concealment: folder in private group is hidden
        cross_item = next(i for i in resp.json()["items"] if i["id"] == self.m_shared_cross.pk)
        self.assertIsNone(cross_item["folder"])
        self.assertIsNone(cross_item["folder_id"])
        self.assertFalse(cross_item["folder_accessible"])
        self.assertEqual(cross_item["group_ids"], [self.group_pub.pk])
        self.assertEqual(cross_item["collection_ids"], [self.col_pub.pk])

        # Folder recursive=true vs recursive=false
        rec_true = self.client.get(f"{url}?folder={self.folder_root.pk}&recursive=true", **headers)
        self.assertEqual(
            {i["id"] for i in rec_true.json()["items"]},
            {self.m_root.pk, self.m_child.pk},
        )
        rec_false = self.client.get(f"{url}?folder={self.folder_root.pk}&recursive=false", **headers)
        self.assertEqual([i["id"] for i in rec_false.json()["items"]], [self.m_root.pk])

        # Exact tag match ("ml" must not match "html")
        tag_resp = self.client.get(f"{url}?tag=ml", **headers)
        self.assertEqual(
            {i["id"] for i in tag_resp.json()["items"]},
            {self.m_root.pk, self.m_shared_cross.pk},
        )

        # Starred filter
        starred_resp = self.client.get(f"{url}?starred=true", **headers)
        self.assertEqual([i["id"] for i in starred_resp.json()["items"]], [self.m_root.pk])
        self.assertTrue(starred_resp.json()["items"][0]["starred"])

        # Publication filters + q DB fallback
        pub_resp = self.client.get(
            f"{url}?year=2025&author=Jane&journal=ICML&doi=10.1000/beta&q=transformer", **headers
        )
        self.assertEqual([i["id"] for i in pub_resp.json()["items"]], [self.m_child.pk])
        self.assertIsNotNone(pub_resp.json()["items"][0]["snippet"])

    def test_explicit_unauthorized_group_or_folder_returns_404(self):
        url = reverse("agent_api:materials_list")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}

        self.assertEqual(self.client.get(f"{url}?group={self.group_priv.pk}", **headers).status_code, 404)
        self.assertEqual(self.client.get(f"{url}?group=999999", **headers).status_code, 404)
        self.assertEqual(self.client.get(f"{url}?folder={self.folder_priv.pk}", **headers).status_code, 404)
        self.assertEqual(self.client.get(f"{url}?folder={self.folder_deleted.pk}", **headers).status_code, 404)
        # Folder not belonging to specified group -> 404
        mismatch = self.client.get(
            f"{url}?group={self.group_priv.pk}&folder={self.folder_root.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.member_raw}",
        )
        self.assertEqual(mismatch.status_code, 404)

        # Unauthorized private collection (even on cross-group shared material), inactive collection, or missing -> 404
        self.assertEqual(self.client.get(f"{url}?collection={self.col_priv.pk}", **headers).status_code, 404)
        self.assertEqual(self.client.get(f"{url}?collection={self.col_inactive.pk}", **headers).status_code, 404)
        self.assertEqual(self.client.get(f"{url}?collection=999999", **headers).status_code, 404)

        admin = _create_verified_user("search_admin", is_staff=True)
        _, admin_raw = PersonalAccessToken.create_token(user=admin, name="SA", scopes=["read"])
        self.assertEqual(
            self.client.get(
                f"{url}?collection={self.col_inactive.pk}",
                HTTP_AUTHORIZATION=f"Bearer {admin_raw}",
            ).status_code,
            404,
        )

        # Accessible collection returns matching visible materials
        ok_col = self.client.get(f"{url}?group={self.group_pub.pk}&collection={self.col_pub.pk}", **headers)
        self.assertEqual(ok_col.status_code, 200)
        self.assertEqual({i["id"] for i in ok_col.json()["items"]}, {self.m_root.pk, self.m_shared_cross.pk})

    def test_fields_projection_pagination_and_validation_errors(self):
        url = reverse("agent_api:materials_list")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}

        resp = self.client.get(f"{url}?fields=id,title,version_token&sort=title&page=1&page_size=2", **headers)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body["items"]), 2)
        for item in body["items"]:
            self.assertEqual(set(item.keys()), {"id", "title", "version_token"})
        self.assertEqual(body["pagination"]["total_items"], 3)
        self.assertEqual(body["pagination"]["total_pages"], 2)
        self.assertTrue(body["pagination"]["has_next"])

        # Out-of-range page returns empty items cleanly
        page_empty = self.client.get(f"{url}?page=99&page_size=2", **headers)
        self.assertEqual(page_empty.status_code, 200)
        self.assertEqual(page_empty.json()["items"], [])
        self.assertTrue(page_empty.json()["pagination"]["has_previous"])

        # Invalid params -> 400 VALIDATION_ERROR
        for bad_qs in (
            "fields=id,bad_field",
            "fields=id,,title",
            "page=0",
            "page_size=101",
            "sort=drop_table",
            "recursive=maybe",
            "after=2024-99-99",
            "record_type=other",
            "type=.",
            "type=..",
        ):
            bad_resp = self.client.get(f"{url}?{bad_qs}", **headers)
            self.assertEqual(bad_resp.status_code, 400, bad_qs)
            self.assertEqual(bad_resp.json()["error"]["code"], "VALIDATION_ERROR")

    def test_meilisearch_branch_mocked(self):
        url = reverse("agent_api:materials_list")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"hits": [{"id": self.m_root.pk}, {"id": self.m_priv_only.pk}]}
        mock_resp.raise_for_status.return_value = None

        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.services.search.requests.post", return_value=mock_resp) as mock_post,
        ):
            resp = self.client.get(f"{url}?q=Alpha&starred=true&tag=ml", **headers)

        self.assertEqual(resp.status_code, 200)
        mock_post.assert_called_once()
        data = resp.json()
        self.assertEqual([i["id"] for i in data["items"]], [self.m_root.pk])
        self.assertEqual(data["items"][0]["group_ids"], [self.group_pub.pk])


class AgentAPIMaterialDetailTextDownloadTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.tmp_dir.name, MEILI_ENABLED=False)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.member = _create_verified_user("detail_member", first_name="Ming", last_name="Li")
        self.outsider = _create_verified_user("detail_outsider")
        self.member_tok, self.member_raw = PersonalAccessToken.create_token(
            user=self.member, name="DetM", scopes=["read"]
        )
        _, self.outsider_raw = PersonalAccessToken.create_token(user=self.outsider, name="DetO", scopes=["read"])

        self.group_pub = ArchiveGroup.objects.create(name="Open Group", is_public=True, is_active=True)
        self.group_priv = ArchiveGroup.objects.create(name="Closed Group", is_public=False, is_active=True)
        self.group_priv.members.add(self.member)

        self.folder_pub = Folder.objects.create(group=self.group_pub, name="Docs", created_by=self.member)
        self.folder_priv = Folder.objects.create(group=self.group_priv, name="SecretDocs", created_by=self.member)

        self.m_pub, self.v1 = _make_material(
            title="Attention Is All You Need",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_pub,
            record_type=Material.RecordType.PUBLICATION,
            filename="paper.txt",
            content=b"0123456789ABCDEFGHIJ",
            extension=".txt",
            extracted_text="0123456789ABCDEFGHIJ",
        )
        PublicationMetadata.objects.create(
            material=self.m_pub,
            authors="Ashish Vaswani and Noam Shazeer",
            publication_year=2017,
            journal_name="NeurIPS",
            pages="5998--6008",
            doi="10.5555/3295222.3295349",
        )
        # Add v2 to m_pub
        self.v2 = MaterialVersion.objects.create(
            material=self.m_pub,
            version_number=2,
            original_file=SimpleUploadedFile("paper_v2.txt", b"VERSION2_PAYLOAD_BYTES"),
            original_name="paper_v2.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=22,
            sha256="b" * 64,
            extracted_text="ABCDEFGHIJKLMNOPQRSTUVWXYZ",
            status=MaterialVersion.Status.READY,
            created_by=self.member,
        )
        self.m_pub.current_version = self.v2
        self.m_pub.save(update_fields=["current_version"])

        self.m_other_pub, _ = _make_material(
            title="Accessible Target Dataset",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_pub,
        )
        self.m_priv, self.v_priv = _make_material(
            title="Secret Target Material",
            uploaded_by=self.member,
            groups=[self.group_priv],
            folder=self.folder_priv,
        )
        self.m_deleted_target, _ = _make_material(
            title="Soft Deleted Target",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_pub,
        )
        self.m_deleted_target.deleted_at = timezone.now()
        self.m_deleted_target.save(update_fields=["deleted_at"])

        MaterialRelation.link(
            self.m_pub,
            self.m_other_pub,
            relation_type=MaterialRelation.RelationType.PAPER_DATASET,
            created_by=self.member,
        )
        MaterialRelation.link(
            self.m_priv, self.m_pub, relation_type=MaterialRelation.RelationType.PAPER_CODE, created_by=self.member
        )
        MaterialRelation.link(
            self.m_pub,
            self.m_deleted_target,
            relation_type=MaterialRelation.RelationType.RELATED,
            created_by=self.member,
        )

        MaterialAnnotation.objects.create(
            material=self.m_pub, version=self.v1, version_number=1, author=self.member, body="Check v1 table"
        )
        MaterialAnnotation.objects.create(
            material=self.m_pub, version=self.v2, version_number=2, author=self.member, body="Verified v2"
        )
        StarredMaterial.objects.create(user=self.outsider, material=self.m_pub)

    def test_detail_returns_metadata_citations_annotations_and_filters_relations(self):
        url = reverse("agent_api:material_detail", args=[self.m_pub.pk])
        resp = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {self.outsider_raw}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        self.assertEqual(data["id"], self.m_pub.pk)
        self.assertEqual(data["version_token"], _version_token(self.m_pub.updated_at))
        self.assertTrue(data["starred"])
        self.assertEqual(data["star_count"], 1)
        self.assertFalse(data["can_manage"])
        self.assertEqual([v["version_number"] for v in data["versions"]], [2, 1])
        for v in data["versions"]:
            self.assertNotIn("extracted_text", v)
            self.assertNotIn("original_file", v)
        self.assertIn("@article", data["citations"]["bibtex"])
        self.assertIn("[J]", data["citations"]["gbt7714"])
        self.assertIn("2017", data["citations"]["apa"])
        self.assertEqual(len(data["annotations"]), 2)

        # Only m_other_pub relation is visible to outsider; m_priv and m_deleted_target MUST NOT leak
        self.assertEqual(len(data["relations"]), 1)
        self.assertEqual(data["relations"][0]["target"]["id"], self.m_other_pub.pk)
        raw_json = resp.content.decode("utf-8")
        self.assertNotIn("Secret Target Material", raw_json)
        self.assertNotIn("Soft Deleted Target", raw_json)

        # Unauthorized or deleted material -> 404
        self.assertEqual(
            self.client.get(
                reverse("agent_api:material_detail", args=[self.m_priv.pk]),
                HTTP_AUTHORIZATION=f"Bearer {self.outsider_raw}",
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse("agent_api:material_detail", args=[self.m_deleted_target.pk]),
                HTTP_AUTHORIZATION=f"Bearer {self.outsider_raw}",
            ).status_code,
            404,
        )

    def test_text_slicing_boundaries_versions_and_truncation_flags(self):
        url = reverse("agent_api:material_text", args=[self.m_pub.pk])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}

        # Default current version (v2: "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        resp1 = self.client.get(f"{url}?offset=0&limit=10", **headers)
        self.assertEqual(resp1.status_code, 200)
        b1 = resp1.json()
        self.assertEqual(b1["version_id"], self.v2.pk)
        self.assertEqual(b1["version_number"], 2)
        self.assertEqual(b1["text"], "ABCDEFGHIJ")
        self.assertEqual(b1["total_length"], 26)
        self.assertTrue(b1["has_more"])
        self.assertFalse(b1["truncated_at_extraction"])

        # Tail slice
        resp2 = self.client.get(f"{url}?offset=20&limit=10", **headers)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()["text"], "UVWXYZ")
        self.assertFalse(resp2.json()["has_more"])

        # Offset past end -> empty string, has_more=false
        resp3 = self.client.get(f"{url}?offset=100&limit=10", **headers)
        self.assertEqual(resp3.status_code, 200)
        self.assertEqual(resp3.json()["text"], "")
        self.assertFalse(resp3.json()["has_more"])

        # Specific version v1
        resp_v1 = self.client.get(f"{url}?version_id={self.v1.pk}&offset=0&limit=5", **headers)
        self.assertEqual(resp_v1.status_code, 200)
        self.assertEqual(resp_v1.json()["text"], "01234")
        self.assertEqual(resp_v1.json()["version_number"], 1)

        # Cross-material version_id -> 404
        resp_cross_ver = self.client.get(
            f"{url}?version_id={self.v_priv.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.member_raw}",
        )
        self.assertEqual(resp_cross_ver.status_code, 404)

        # Limit exceeded or invalid params -> 400
        with override_settings(AGENT_API_MAX_TEXT_SLICE=50):
            too_big = self.client.get(f"{url}?limit=51", **headers)
            self.assertEqual(too_big.status_code, 400)
            self.assertEqual(too_big.json()["error"]["code"], "VALIDATION_ERROR")

        for bad_qs in ("offset=-1", "limit=0", "offset=abc", "version_id=abc"):
            bad = self.client.get(f"{url}?{bad_qs}", **headers)
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(bad.json()["error"]["code"], "VALIDATION_ERROR")

        # Extraction truncation detection (>= 1_000_000 chars)
        self.v2.extracted_text = "X" * 1_000_000
        self.v2.save(update_fields=["extracted_text"])
        resp_trunc = self.client.get(f"{url}?limit=10", **headers)
        self.assertEqual(resp_trunc.status_code, 200)
        self.assertTrue(resp_trunc.json()["truncated_at_extraction"])

        # TEXT_PREVIEW_EXTENSIONS fallback truncation when extracted_text is empty
        m_txt, _ = _make_material(
            title="Large Plain Text",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.folder_pub,
            filename="big.txt",
            content=b"A" * 64,
            extension=".txt",
            extracted_text="",
        )
        with override_settings(PREVIEW_TEXT_MAX_BYTES=16):
            resp_txt_trunc = self.client.get(
                reverse("agent_api:material_text", args=[m_txt.pk]) + "?offset=0&limit=10",
                **headers,
            )
        self.assertEqual(resp_txt_trunc.status_code, 200)
        self.assertTrue(resp_txt_trunc.json()["truncated_at_extraction"])
        self.assertEqual(resp_txt_trunc.json()["total_length"], 16)
        self.assertEqual(resp_txt_trunc.json()["text"], "A" * 10)

    def test_downloads_range_etag_x_accel_missing_file_and_audit(self):
        dl_url = reverse("agent_api:material_download", args=[self.m_pub.pk])
        v1_dl_url = reverse("agent_api:material_version_download", args=[self.m_pub.pk, self.v1.pk])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.member_raw}"}

        # Full 200 download
        resp_full = self.client.get(dl_url, REMOTE_ADDR="198.51.100.99", **headers)
        self.assertEqual(resp_full.status_code, 200)
        self.assertEqual(b"".join(resp_full.streaming_content), b"VERSION2_PAYLOAD_BYTES")
        self.assertEqual(resp_full["Cache-Control"], "private, no-store")
        self.assertEqual(resp_full["X-Content-Type-Options"], "nosniff")
        etag = resp_full["ETag"]
        self.assertTrue(RecentMaterialAccess.objects.filter(user=self.member, material=self.m_pub).exists())
        audit = AuditLog.objects.filter(actor=self.member, action="material.download").first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.details["source"], "agent_api")
        self.assertEqual(audit.details["token_prefix"], self.member_tok.prefix)
        self.assertEqual(audit.details["remote_ip"], "198.51.100.99")
        self.assertEqual(audit.details["version"], 2)

        # Range 206 + If-Range match/mismatch
        resp_range = self.client.get(dl_url, HTTP_RANGE="bytes=0-7", HTTP_IF_RANGE=etag, **headers)
        self.assertEqual(resp_range.status_code, 206)
        self.assertEqual(resp_range["Content-Range"], "bytes 0-7/22")
        self.assertEqual(b"".join(resp_range.streaming_content), b"VERSION2")

        resp_if_range_mismatch = self.client.get(
            dl_url, HTTP_RANGE="bytes=0-7", HTTP_IF_RANGE='"stale-etag"', **headers
        )
        self.assertEqual(resp_if_range_mismatch.status_code, 200)
        self.assertEqual(b"".join(resp_if_range_mismatch.streaming_content), b"VERSION2_PAYLOAD_BYTES")

        # Invalid Range 416 (must NOT log download audit)
        count_before_416 = AuditLog.objects.filter(action="material.download").count()
        resp_416 = self.client.get(dl_url, HTTP_RANGE="bytes=999-1000", **headers)
        self.assertEqual(resp_416.status_code, 416)
        self.assertEqual(AuditLog.objects.filter(action="material.download").count(), count_before_416)

        # If-None-Match 304
        resp_304 = self.client.get(dl_url, HTTP_IF_NONE_MATCH=etag, **headers)
        self.assertEqual(resp_304.status_code, 304)

        # Specific version v1 download
        resp_v1 = self.client.get(v1_dl_url, **headers)
        self.assertEqual(resp_v1.status_code, 200)
        self.assertEqual(b"".join(resp_v1.streaming_content), b"0123456789ABCDEFGHIJ")

        # Cross-material version download -> 404 JSON
        bad_ver_url = reverse("agent_api:material_version_download", args=[self.m_pub.pk, self.v_priv.pk])
        self.assertEqual(self.client.get(bad_ver_url, **headers).status_code, 404)

        # X-Accel-Redirect
        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/protected-media"):
            resp_accel = self.client.get(dl_url, **headers)
        self.assertEqual(resp_accel.status_code, 200)
        self.assertTrue(resp_accel["X-Accel-Redirect"].startswith("/protected-media/"))
        self.assertEqual(resp_accel.content, b"")

        # Missing file on disk -> 404 JSON (never 302 HTML redirect!)
        with patch.object(self.v2.original_file.storage, "open", side_effect=OSError("missing")):
            resp_missing = self.client.get(dl_url, **headers)
        self.assertEqual(resp_missing.status_code, 404)
        self.assertEqual(resp_missing.json()["error"]["code"], "NOT_FOUND")


class AgentAPIProjectTreeWorkspaceAndPublicationsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.tmp_dir.name, MEILI_ENABLED=False)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.member = _create_verified_user("ws_member")
        self.outsider = _create_verified_user("ws_outsider")
        _, self.member_raw = PersonalAccessToken.create_token(user=self.member, name="WSM", scopes=["read"])
        _, self.outsider_raw = PersonalAccessToken.create_token(user=self.outsider, name="WSO", scopes=["read"])

        self.group_pub = ArchiveGroup.objects.create(name="OpenProj", is_public=True, is_active=True)
        self.group_priv = ArchiveGroup.objects.create(name="PrivProj", is_public=False, is_active=True)
        self.group_priv.members.add(self.member)

        self.f_root = Folder.objects.create(group=self.group_pub, name="Literature", created_by=self.member)
        self.f_sub = Folder.objects.create(
            group=self.group_pub, parent=self.f_root, name="2025", created_by=self.member
        )
        self.f_deleted = Folder.objects.create(
            group=self.group_pub, name="Trash", created_by=self.member, deleted_at=timezone.now()
        )
        self.f_priv = Folder.objects.create(group=self.group_priv, name="PrivRoot", created_by=self.member)

        self.pub1, _ = _make_material(
            title="Paper One",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.f_sub,
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(
            material=self.pub1,
            authors="Alice Smith",
            publication_year=2024,
            journal_name="IEEE TPAMI",
            doi="10.1109/1",
        )
        self.pub2, _ = _make_material(
            title="Paper Two",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.f_root,
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(
            material=self.pub2,
            authors="Bob Jones",
            publication_year=2025,
            journal_name="CVPR",
            doi="10.1109/2",
        )
        self.pub_priv, _ = _make_material(
            title="Private Paper",
            uploaded_by=self.member,
            groups=[self.group_priv],
            folder=self.f_priv,
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(
            material=self.pub_priv,
            authors="Secret Author",
            publication_year=2025,
            journal_name="SecretConf",
        )
        self.note_mat, _ = _make_material(
            title="Regular Note",
            uploaded_by=self.member,
            groups=[self.group_pub],
            folder=self.f_root,
            record_type=Material.RecordType.MATERIAL,
        )

    def test_project_tree_nested_counts_subtree_and_404_concealment(self):
        tree_url = reverse("agent_api:project_tree", args=[self.group_pub.pk])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}

        resp = self.client.get(tree_url, **headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total_folders"], 2)
        self.assertEqual(len(data["tree"]), 1)
        root = data["tree"][0]
        self.assertEqual(root["id"], self.f_root.pk)
        self.assertEqual(root["material_count"], 2)
        self.assertEqual(root["version_token"], _version_token(self.f_root.updated_at))
        self.assertEqual(len(root["children"]), 1)
        self.assertEqual(root["children"][0]["id"], self.f_sub.pk)
        self.assertEqual(root["children"][0]["material_count"], 1)

        # Subtree via ?folder_id=
        sub_resp = self.client.get(f"{tree_url}?folder_id={self.f_sub.pk}", **headers)
        self.assertEqual(sub_resp.status_code, 200)
        self.assertEqual(len(sub_resp.json()["tree"]), 1)
        self.assertEqual(sub_resp.json()["tree"][0]["id"], self.f_sub.pk)

        # Folder in other group or deleted -> 404
        self.assertEqual(self.client.get(f"{tree_url}?folder_id={self.f_priv.pk}", **headers).status_code, 404)
        self.assertEqual(self.client.get(f"{tree_url}?folder_id={self.f_deleted.pk}", **headers).status_code, 404)
        # Private group -> 404 for outsider
        self.assertEqual(
            self.client.get(reverse("agent_api:project_tree", args=[self.group_priv.pk]), **headers).status_code,
            404,
        )

    def test_workspace_starred_recent_and_saved_filters(self):
        StarredMaterial.objects.create(user=self.outsider, material=self.pub1)
        StarredMaterial.objects.create(user=self.outsider, material=self.pub2)
        RecentMaterialAccess.record(self.outsider, self.pub1, accessed_at=timezone.now() - timedelta(minutes=5))
        RecentMaterialAccess.record(self.member, self.pub_priv, accessed_at=timezone.now())
        RecentMaterialAccess.record(self.member, self.pub2, accessed_at=timezone.now())
        sf_own = SavedFilter.objects.create(
            user=self.outsider,
            name="My Papers",
            query_string="record_type=publication",
            query_params={"record_type": "publication"},
        )
        SavedFilter.objects.create(
            user=self.member, name="Member Filter", query_string="q=secret", query_params={"q": "secret"}
        )

        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}

        # Starred
        starred_resp = self.client.get(reverse("agent_api:workspace_starred") + "?q=Paper%20One", **headers)
        self.assertEqual(starred_resp.status_code, 200)
        self.assertEqual([i["id"] for i in starred_resp.json()["items"]], [self.pub1.pk])
        self.assertIn("starred_at", starred_resp.json()["items"][0])

        # Recent (tab=all/personal/team, outsider never sees pub_priv)
        recent_all = self.client.get(reverse("agent_api:workspace_recent"), **headers)
        self.assertEqual(recent_all.status_code, 200)
        body = recent_all.json()
        self.assertEqual([i["material"]["id"] for i in body["personal_items"]], [self.pub1.pk])
        team_ids = {i["material"]["id"] for i in body["team_accesses"]}
        self.assertNotIn(self.pub_priv.pk, team_ids)
        self.assertIn(self.pub2.pk, team_ids)

        recent_personal = self.client.get(reverse("agent_api:workspace_recent") + "?tab=personal&page=1", **headers)
        self.assertEqual(recent_personal.status_code, 200)
        self.assertIsNotNone(recent_personal.json()["pagination"])

        recent_bad = self.client.get(reverse("agent_api:workspace_recent") + "?tab=unknown", **headers)
        self.assertEqual(recent_bad.status_code, 400)

        # Saved filters
        filters_resp = self.client.get(reverse("agent_api:saved_filters"), **headers)
        self.assertEqual(filters_resp.status_code, 200)
        self.assertEqual(filters_resp.json()["count"], 1)
        self.assertEqual(filters_resp.json()["items"][0]["id"], sf_own.pk)
        self.assertEqual(filters_resp.json()["items"][0]["version_token"], _version_token(sf_own.updated_at))

    def test_publications_list_filters_and_batch_citations_with_concealment(self):
        url = reverse("agent_api:publications_list")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.outsider_raw}"}

        # List only publications (note_mat excluded, pub_priv excluded)
        list_resp = self.client.get(url, **headers)
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual({i["id"] for i in list_resp.json()["items"]}, {self.pub1.pk, self.pub2.pk})

        # Filters + q DB fallback + mocked Meilisearch + unauthorized group 404
        filtered = self.client.get(f"{url}?year=2024&author=Alice&journal=TPAMI&q=Paper%20One", **headers)
        self.assertEqual([i["id"] for i in filtered.json()["items"]], [self.pub1.pk])
        self.assertEqual(self.client.get(f"{url}?group={self.group_priv.pk}", **headers).status_code, 404)

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"hits": [{"id": self.pub2.pk}, {"id": self.pub_priv.pk}]}
        mock_resp.raise_for_status.return_value = None
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.services.search.requests.post", return_value=mock_resp),
        ):
            meili_pub = self.client.get(f"{url}?q=Paper", **headers)
        self.assertEqual(meili_pub.status_code, 200)
        self.assertEqual([i["id"] for i in meili_pub.json()["items"]], [self.pub2.pk])

        # Batch citation export JSON
        batch_json = self.client.get(f"{url}?ids={self.pub2.pk},{self.pub1.pk}", **headers)
        self.assertEqual(batch_json.status_code, 200)
        self.assertEqual([i["id"] for i in batch_json.json()["items"]], [self.pub2.pk, self.pub1.pk])
        self.assertIn("bibtex", batch_json.json()["items"][0]["citations"])

        # Batch citation export bibtex / gbt7714 / apa + AuditLog
        for fmt, marker in (
            ("bibtex", "@article{material"),
            ("gbt7714", "[J]."),
            ("apa", "https://doi.org/10.1109/"),
        ):
            exp = self.client.get(f"{url}?ids={self.pub1.pk},{self.pub2.pk}&format={fmt}", **headers)
            self.assertEqual(exp.status_code, 200)
            self.assertIn(marker, exp.content.decode("utf-8"))
        self.assertEqual(
            AuditLog.objects.filter(actor=self.outsider, action="publication.export").count(),
            3,
        )

        # Unauthorized publication ID, non-publication material ID, or missing ID -> 404
        for bad_id in (self.pub_priv.pk, self.note_mat.pk, 999999):
            miss = self.client.get(f"{url}?ids={self.pub1.pk},{bad_id}", **headers)
            self.assertEqual(miss.status_code, 404)
            self.assertEqual(miss.json()["error"]["code"], "NOT_FOUND")

        # RIS export now supported -> 200; invalid format -> 400
        ris_resp = self.client.get(f"{url}?ids={self.pub1.pk}&format=ris", **headers)
        self.assertEqual(ris_resp.status_code, 200)
        self.assertIn("TY  -", ris_resp.content.decode("utf-8"))

        # Invalid ids / format -> 400
        self.assertEqual(self.client.get(f"{url}?ids=1,,2", **headers).status_code, 400)
        self.assertEqual(self.client.get(f"{url}?ids={self.pub1.pk}&format=invalid_fmt", **headers).status_code, 400)
