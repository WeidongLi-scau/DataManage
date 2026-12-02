import hashlib
import http.server
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, LiveServerTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ..admin import PersonalAccessTokenAdmin
from ..forms import PersonalAccessTokenCreateForm, TeamInfoPasswordChangeForm
from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Material,
    MaterialCollection,
    MaterialRelation,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    StarredMaterial,
    StoredFile,
    UserAccountState,
)
from ..permissions import (
    accessible_collections,
    accessible_groups,
    can_manage_material,
    manageable_groups,
    managed_group_id_set,
)
from ..services.folders import can_create, can_manage_folder, folder_choices, visible_folders
from ..views._helpers import _version_token

User = get_user_model()
CLI_PATH = Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _create_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    collections: list[MaterialCollection] | None = None,
    content: bytes = b"batch3-test-content",
    file_name: str = "doc.txt",
    record_type: str = Material.RecordType.MATERIAL,
    doi: str = "",
) -> tuple[Material, MaterialVersion]:
    digest = _sha256_bytes(content)
    blob, _ = StoredFile.objects.get_or_create(
        sha256=digest,
        defaults={
            "file": SimpleUploadedFile(file_name, content),
            "file_size": len(content),
            "content_type": "text/plain",
        },
    )
    mat = Material.objects.create(
        title=title,
        uploaded_by=uploaded_by,
        folder=folder,
        record_type=record_type,
    )
    mat.groups.set(groups)
    if collections:
        mat.collections.set(collections)
    ver = MaterialVersion.objects.create(
        material=mat,
        version_number=1,
        stored_file=blob,
        original_file=blob.file.name,
        original_name=file_name,
        extension=Path(file_name).suffix.lower(),
        content_type="text/plain",
        file_size=len(content),
        sha256=digest,
        created_by=uploaded_by,
        status=MaterialVersion.Status.READY,
        extracted_text=f"Extracted text for {title}",
    )
    mat.current_version = ver
    mat.save(update_fields=["current_version", "updated_at"])
    if record_type == Material.RecordType.PUBLICATION:
        PublicationMetadata.objects.create(
            material=mat,
            authors="Tester, A.",
            publication_year=2026,
            doi=doi,
        )
    return mat, ver


class Batch3PATAllowedGroupsModelFormAndWebTests(TestCase):
    def setUp(self):
        cache.clear()
        self.superuser = User.objects.create_superuser(username="b3_su", password="Password123!")
        UserAccountState.objects.create(user=self.superuser, must_change_password=False)
        self.staff = User.objects.create_user(username="b3_staff", password="Password123!", is_staff=True)
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = User.objects.create_user(username="b3_member", password="Password123!")
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.manager = User.objects.create_user(username="b3_manager", password="Password123!")
        UserAccountState.objects.create(user=self.manager, must_change_password=False)
        self.public_viewer = User.objects.create_user(username="b3_viewer", password="Password123!")
        UserAccountState.objects.create(user=self.public_viewer, must_change_password=False)

        self.group_a = ArchiveGroup.objects.create(name="B3 Alpha", is_public=False)
        self.group_a.members.add(self.member)
        self.group_a.managers.add(self.manager)

        self.group_b = ArchiveGroup.objects.create(name="B3 Beta", is_public=False)
        self.group_b.members.add(self.member)

        self.group_secret = ArchiveGroup.objects.create(name="B3 Secret", is_public=False)
        self.public_group = ArchiveGroup.objects.create(name="B3 Public", is_public=True)
        self.public_group.members.add(self.member)

    def test_pat_allowed_groups_model_admin_and_fail_closed_behavior(self):
        self.assertEqual(PersonalAccessTokenAdmin.filter_horizontal, ("allowed_groups",))

        unscoped, _ = PersonalAccessToken.create_token(user=self.member, name="Unscoped", scopes=["read"])
        self.assertFalse(unscoped.is_group_scoped)
        self.assertEqual(unscoped.configured_allowed_group_ids(), set())

        scoped, _ = PersonalAccessToken.create_token(
            user=self.member,
            name="ScopedA",
            scopes=["read"],
            allowed_groups=[self.group_a],
        )
        self.assertTrue(scoped.is_group_scoped)
        self.assertEqual(scoped.configured_allowed_group_ids(), {self.group_a.pk})
        self.assertEqual(
            set(accessible_groups(self.member, token=scoped).values_list("pk", flat=True)),
            {self.group_a.pk},
        )

        # Deactivating group_a must fail closed (still is_group_scoped=True, 0 accessible groups)
        self.group_a.is_active = False
        self.group_a.save(update_fields=["is_active"])
        scoped.refresh_from_db()
        self.assertTrue(scoped.is_group_scoped)
        self.assertEqual(list(accessible_groups(self.member, token=scoped)), [])

        # Reactivating and removing member from group_a also fails closed
        self.group_a.is_active = True
        self.group_a.save(update_fields=["is_active"])
        self.group_a.members.remove(self.member)
        self.assertTrue(scoped.is_group_scoped)
        self.assertEqual(list(accessible_groups(self.member, token=scoped)), [])

    def test_pat_create_form_rejects_unauthorized_groups(self):
        form_qs = list(PersonalAccessTokenCreateForm(user=self.member).fields["allowed_groups"].queryset)
        self.assertNotIn(self.group_secret, form_qs)
        self.assertIn(self.group_a, form_qs)

        bad_form = PersonalAccessTokenCreateForm(
            {"name": "BadScope", "scopes": ["read"], "allowed_groups": [str(self.group_secret.pk)]},
            user=self.member,
        )
        self.assertFalse(bad_form.is_valid())
        self.assertIn("allowed_groups", bad_form.errors)

    def test_web_pat_create_ui_badges_audit_and_query_budget(self):
        self.client.force_login(self.member)

        # Create scoped PAT via /account/agent-skill/
        resp_skill = self.client.post(
            reverse("agent_skill"),
            {
                "section": "pat_create",
                "name": "Scoped Alpha CLI",
                "scopes": ["read", "write"],
                "allowed_groups": [str(self.group_a.pk)],
            },
        )
        self.assertEqual(resp_skill.status_code, 200)
        html_skill = resp_skill.content.decode("utf-8")
        self.assertIn("Scoped Alpha CLI", html_skill)
        self.assertIn(self.group_a.name, html_skill)
        self.assertIn("~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py", html_skill)
        self.assertNotIn("python3 scripts/teaminfo_cli.py", html_skill)

        scoped_tok = PersonalAccessToken.objects.get(user=self.member, name="Scoped Alpha CLI")
        self.assertEqual(scoped_tok.configured_allowed_group_ids(), {self.group_a.pk})
        audit_entry = AuditLog.objects.get(actor=self.member, action="token.create", object_id=str(scoped_tok.pk))
        self.assertEqual(audit_entry.details["allowed_group_ids"], [self.group_a.pk])
        self.assertNotIn("plaintext", audit_entry.details)
        self.assertNotIn("token_hash", audit_entry.details)

        # Create unscoped PAT via /account/
        resp_account = self.client.post(
            reverse("personal_settings"),
            {
                "section": "pat_create",
                "name": "Unscoped Legacy CLI",
                "scopes": ["read"],
            },
        )
        self.assertEqual(resp_account.status_code, 200)
        html_account = resp_account.content.decode("utf-8")
        self.assertIn("全部已授权分组", html_account)
        self.assertIn("同时吊销所有现有 Agent 访问令牌（推荐）", html_account)
        self.assertIn('name="revoke_existing_tokens_present" value="1"', html_account)

        # If group_a is deactivated, PAT table renders clear invalid-group badge
        self.group_a.is_active = False
        self.group_a.save(update_fields=["is_active"])
        resp_deactivated = self.client.get(reverse("agent_skill"))
        self.assertIn("授权分组已失效", resp_deactivated.content.decode("utf-8"))
        self.group_a.is_active = True
        self.group_a.save(update_fields=["is_active"])

        # Staff visits /manage/users/ within <= 10 queries and sees scoped group badge
        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as ctx:
            manage_resp = self.client.get(reverse("manage_users"))
        self.assertEqual(manage_resp.status_code, 200)
        self.assertLessEqual(len(ctx), 10, f"manage_users queries={len(ctx)}")
        self.assertIn(self.group_a.name, manage_resp.content.decode("utf-8"))


class Batch3APIGroupScopingRolesAndErrorsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        self.superuser = User.objects.create_superuser(username="b3_api_su", password="Password123!")
        UserAccountState.objects.create(user=self.superuser, must_change_password=False)
        self.staff = User.objects.create_user(username="b3_api_staff", password="Password123!", is_staff=True)
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.mgr = User.objects.create_user(username="b3_api_mgr", password="Password123!")
        UserAccountState.objects.create(user=self.mgr, must_change_password=False)
        self.member = User.objects.create_user(username="b3_api_mem", password="Password123!")
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.viewer = User.objects.create_user(username="b3_api_viewer", password="Password123!")
        UserAccountState.objects.create(user=self.viewer, must_change_password=False)

        self.group_a = ArchiveGroup.objects.create(name="API Alpha", is_public=False)
        self.group_a.managers.add(self.mgr)
        self.group_a.members.add(self.member)

        self.group_b = ArchiveGroup.objects.create(name="API Beta", is_public=False)
        self.group_b.members.add(self.member, self.mgr)

        self.public_group = ArchiveGroup.objects.create(name="API Public", is_public=True)
        self.public_group.members.add(self.member)
        # Note: self.viewer and self.mgr are NOT members of public_group -> role "public"

        self.inactive_group = ArchiveGroup.objects.create(name="API Inactive", is_public=False, is_active=False)

        self.folder_a = Folder.objects.create(group=self.group_a, name="FolderA", created_by=self.member)
        self.folder_b = Folder.objects.create(group=self.group_b, name="FolderB", created_by=self.member)
        self.folder_pub = Folder.objects.create(group=self.public_group, name="FolderPub", created_by=self.staff)

        self.col_a = MaterialCollection.objects.create(name="Col A", created_by=self.staff)
        self.col_a.groups.add(self.group_a)
        self.col_b = MaterialCollection.objects.create(name="Col B", created_by=self.staff)
        self.col_b.groups.add(self.group_b)
        self.col_ab = MaterialCollection.objects.create(name="Col AB", created_by=self.staff)
        self.col_ab.groups.add(self.group_a, self.group_b)

        with override_settings(MEDIA_ROOT=Path(self.tmpdir.name)):
            self.mat_a, self.ver_a = _create_material(
                title="Alpha Only Paper",
                uploaded_by=self.member,
                groups=[self.group_a],
                folder=self.folder_a,
                collections=[self.col_a],
                content=b"alpha-unique-payload",
                record_type=Material.RecordType.PUBLICATION,
                doi="10.1000/alpha",
            )
            self.mat_b, self.ver_b = _create_material(
                title="Beta Only Paper",
                uploaded_by=self.member,
                groups=[self.group_b],
                folder=self.folder_b,
                collections=[self.col_b],
                content=b"beta-unique-payload",
                record_type=Material.RecordType.PUBLICATION,
                doi="10.1000/beta",
            )
            self.mat_pub, self.ver_pub = _create_material(
                title="Public Only Paper",
                uploaded_by=self.staff,
                groups=[self.public_group],
                folder=self.folder_pub,
                content=b"public-unique-payload",
                record_type=Material.RecordType.PUBLICATION,
                doi="10.1000/public",
            )
            self.mat_ab, self.ver_ab = _create_material(
                title="Shared AB Material",
                uploaded_by=self.staff,
                groups=[self.group_a, self.group_b],
                folder=self.folder_b,
                collections=[self.col_a, self.col_b, self.col_ab],
                content=b"shared-ab-payload",
            )
            MaterialRelation.link(self.mat_ab, self.mat_b, created_by=self.staff)
            MaterialRelation.link(self.mat_ab, self.mat_a, created_by=self.staff)

        StarredMaterial.objects.create(user=self.staff, material=self.mat_a)
        StarredMaterial.objects.create(user=self.staff, material=self.mat_b)

    def _auth(self, raw: str) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}

    def test_me_endpoint_group_roles_precedence_and_token_scoping(self):
        _, staff_unscoped = PersonalAccessToken.create_token(user=self.staff, name="SU", scopes=["read"])
        _, staff_scoped = PersonalAccessToken.create_token(
            user=self.staff, name="SS", scopes=["read"], allowed_groups=[self.group_a]
        )
        _, mgr_unscoped = PersonalAccessToken.create_token(user=self.mgr, name="MU", scopes=["read"])
        _, mem_unscoped = PersonalAccessToken.create_token(user=self.member, name="MemU", scopes=["read"])
        _, viewer_unscoped = PersonalAccessToken.create_token(user=self.viewer, name="VU", scopes=["read"])

        # Staff unscoped
        r_su = self.client.get("/api/v1/me/", **self._auth(staff_unscoped)).json()
        self.assertFalse(r_su["token"]["is_group_scoped"])
        self.assertEqual(r_su["token"]["allowed_group_ids"], [])
        su_roles = {g["id"]: g for g in r_su["accessible_groups"]}
        self.assertEqual(su_roles[self.group_a.pk]["role"], "staff")
        self.assertTrue(su_roles[self.group_a.pk]["can_create"])
        self.assertTrue(su_roles[self.group_a.pk]["can_manage_folders"])
        self.assertIn(self.public_group.pk, su_roles)

        # Staff scoped to group_a only (excludes group_b and public_group)
        r_ss = self.client.get("/api/v1/me/", **self._auth(staff_scoped)).json()
        self.assertTrue(r_ss["token"]["is_group_scoped"])
        self.assertEqual(r_ss["token"]["allowed_group_ids"], [self.group_a.pk])
        self.assertEqual([g["id"] for g in r_ss["accessible_groups"]], [self.group_a.pk])
        col_map = {c["id"]: c for c in r_ss["accessible_collections"]}
        self.assertIn(self.col_a.pk, col_map)
        self.assertIn(self.col_ab.pk, col_map)
        self.assertNotIn(self.col_b.pk, col_map)
        self.assertEqual(col_map[self.col_ab.pk]["group_ids"], [self.group_a.pk])

        # Manager: manager on group_a, member on group_b, public on public_group
        r_mgr = self.client.get("/api/v1/me/", **self._auth(mgr_unscoped)).json()
        mgr_roles = {g["id"]: g for g in r_mgr["accessible_groups"]}
        self.assertEqual(mgr_roles[self.group_a.pk]["role"], "manager")
        self.assertTrue(mgr_roles[self.group_a.pk]["can_create"])
        self.assertTrue(mgr_roles[self.group_a.pk]["can_manage_folders"])
        self.assertEqual(mgr_roles[self.group_b.pk]["role"], "member")
        self.assertTrue(mgr_roles[self.group_b.pk]["can_create"])
        self.assertFalse(mgr_roles[self.group_b.pk]["can_manage_folders"])
        self.assertEqual(mgr_roles[self.public_group.pk]["role"], "public")
        self.assertFalse(mgr_roles[self.public_group.pk]["can_create"])
        self.assertFalse(mgr_roles[self.public_group.pk]["can_manage_folders"])

        # Member: member on public_group too
        r_mem = self.client.get("/api/v1/me/", **self._auth(mem_unscoped)).json()
        mem_roles = {g["id"]: g for g in r_mem["accessible_groups"]}
        self.assertEqual(mem_roles[self.public_group.pk]["role"], "member")
        self.assertTrue(mem_roles[self.public_group.pk]["can_create"])
        self.assertFalse(mem_roles[self.public_group.pk]["can_manage_folders"])

        # Viewer: only public_group with role=public
        r_v = self.client.get("/api/v1/me/", **self._auth(viewer_unscoped)).json()
        self.assertEqual(len(r_v["accessible_groups"]), 1)
        self.assertEqual(r_v["accessible_groups"][0]["role"], "public")
        self.assertFalse(r_v["accessible_groups"][0]["can_create"])
        self.assertFalse(r_v["accessible_groups"][0]["can_manage_folders"])

    def test_staff_and_superuser_group_scoped_pat_zero_leakage_across_all_endpoints(self):
        with override_settings(MEDIA_ROOT=Path(self.tmpdir.name)):
            _, su_scoped = PersonalAccessToken.create_token(
                user=self.superuser,
                name="SU-AlphaOnly",
                scopes=["read", "write", "delete"],
                allowed_groups=[self.group_a],
            )
            _, staff_scoped = PersonalAccessToken.create_token(
                user=self.staff,
                name="Staff-AlphaOnly",
                scopes=["read", "write", "delete"],
                allowed_groups=[self.group_a],
            )

            for raw_tok in (su_scoped, staff_scoped):
                # 1. List materials excludes beta & public
                list_resp = self.client.get("/api/v1/materials/", **self._auth(raw_tok))
                self.assertEqual(list_resp.status_code, 200)
                item_ids = {item["id"] for item in list_resp.json()["items"]}
                self.assertEqual(item_ids, {self.mat_a.pk, self.mat_ab.pk})
                self.assertNotIn(self.mat_b.pk, item_ids)
                self.assertNotIn(self.mat_pub.pk, item_ids)

                # Filtering by group_b / public_group / folder_b / col_b -> 404
                self.assertEqual(
                    self.client.get(f"/api/v1/materials/?group={self.group_b.pk}", **self._auth(raw_tok)).status_code,
                    404,
                )
                self.assertEqual(
                    self.client.get(
                        f"/api/v1/materials/?group={self.public_group.pk}", **self._auth(raw_tok)
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    self.client.get(f"/api/v1/materials/?folder={self.folder_b.pk}", **self._auth(raw_tok)).status_code,
                    404,
                )
                self.assertEqual(
                    self.client.get(
                        f"/api/v1/materials/?collection={self.col_b.pk}", **self._auth(raw_tok)
                    ).status_code,
                    404,
                )

                # 2. Direct detail/text/download/tree/starred/recent/publications conceal beta & public
                for hidden_id in (self.mat_b.pk, self.mat_pub.pk):
                    self.assertEqual(
                        self.client.get(f"/api/v1/materials/{hidden_id}/", **self._auth(raw_tok)).status_code, 404
                    )
                    self.assertEqual(
                        self.client.get(f"/api/v1/materials/{hidden_id}/text/", **self._auth(raw_tok)).status_code, 404
                    )
                    self.assertEqual(
                        self.client.get(f"/api/v1/materials/{hidden_id}/download/", **self._auth(raw_tok)).status_code,
                        404,
                    )
                self.assertEqual(
                    self.client.get(f"/api/v1/projects/{self.group_b.pk}/tree/", **self._auth(raw_tok)).status_code, 404
                )
                self.assertEqual(
                    self.client.get(
                        f"/api/v1/projects/{self.public_group.pk}/tree/", **self._auth(raw_tok)
                    ).status_code,
                    404,
                )

                starred_ids = {
                    i["id"]
                    for i in self.client.get("/api/v1/workspace/starred/", **self._auth(raw_tok)).json()["items"]
                }
                self.assertNotIn(self.mat_b.pk, starred_ids)

                pub_ids = {
                    i["id"] for i in self.client.get("/api/v1/publications/", **self._auth(raw_tok)).json()["items"]
                }
                self.assertEqual(pub_ids, {self.mat_a.pk})

                # 3. check-hash does NOT leak beta or public hashes
                chk_resp = self.client.post(
                    "/api/v1/materials/check-hash/",
                    data=json.dumps({"hashes": [self.ver_a.sha256, self.ver_b.sha256, self.ver_pub.sha256]}),
                    content_type="application/json",
                    **self._auth(raw_tok),
                )
                self.assertEqual(chk_resp.status_code, 200)
                chk_results = {r["sha256"]: r for r in chk_resp.json()["results"]}
                self.assertTrue(chk_results[self.ver_a.sha256]["duplicate"])
                self.assertFalse(chk_results[self.ver_b.sha256]["duplicate"])
                self.assertFalse(chk_results[self.ver_pub.sha256]["duplicate"])

                # 4. import-bib does NOT leak beta/public duplicates and returns 404 if targeting beta/public
                bib_dry = self.client.post(
                    "/api/v1/publications/import-bib/",
                    data=json.dumps(
                        {
                            "dry_run": True,
                            "group_ids": [self.group_a.pk],
                            "bibtex": (
                                "@article{a, title={Alpha Only Paper}, doi={10.1000/alpha}, year={2026}}\n"
                                "@article{b, title={Beta Only Paper}, doi={10.1000/beta}, year={2026}}\n"
                                "@article{p, title={Public Only Paper}, doi={10.1000/public}, year={2026}}\n"
                            ),
                        }
                    ),
                    content_type="application/json",
                    **self._auth(raw_tok),
                )
                self.assertEqual(bib_dry.status_code, 200)
                entries = bib_dry.json()["entries"]
                self.assertTrue(entries[0]["has_duplicate"])
                self.assertFalse(entries[1]["has_duplicate"])
                self.assertFalse(entries[2]["has_duplicate"])

                bib_404 = self.client.post(
                    "/api/v1/publications/import-bib/",
                    data=json.dumps(
                        {
                            "dry_run": True,
                            "group_ids": [self.group_b.pk],
                            "bibtex": "@article{x, title={X}, year={2026}}",
                        }
                    ),
                    content_type="application/json",
                    **self._auth(raw_tok),
                )
                self.assertEqual(bib_404.status_code, 404)

                # 5. Folder/upload write targeting group_b or public_group returns 404
                self.assertEqual(
                    self.client.post(
                        f"/api/v1/projects/{self.group_b.pk}/folders/",
                        data=json.dumps({"name": "Hack"}),
                        content_type="application/json",
                        **self._auth(raw_tok),
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    self.client.post(
                        "/api/v1/materials/upload/",
                        {"file": SimpleUploadedFile("p.txt", b"pub"), "group_ids": str(self.public_group.pk)},
                        **self._auth(raw_tok),
                    ).status_code,
                    404,
                )

    def test_meilisearch_search_materials_enforces_token_allowed_groups_for_staff(self):
        _, staff_scoped = PersonalAccessToken.create_token(
            user=self.staff, name="StaffMeili", scopes=["read"], allowed_groups=[self.group_a]
        )
        captured_payloads = []

        class FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"hits": [{"id": self.mat_a.pk}, {"id": self.mat_b.pk}]}

        resp_obj = FakeResp()
        resp_obj.json = lambda: {"hits": [{"id": self.mat_a.pk}, {"id": self.mat_b.pk}]}

        def fake_post(url, json=None, headers=None, timeout=None):
            captured_payloads.append(json)
            return resp_obj

        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.services.search.requests.post", side_effect=fake_post),
        ):
            res = self.client.get("/api/v1/materials/?q=Paper", **self._auth(staff_scoped))

        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(captured_payloads), 1)
        self.assertIn(f"group_ids IN [{self.group_a.pk}]", captured_payloads[0]["filter"])
        self.assertEqual([i["id"] for i in res.json()["items"]], [self.mat_a.pk])

    def test_multi_group_material_and_folder_boundaries_under_scoped_staff_pat(self):
        _, staff_scoped = PersonalAccessToken.create_token(
            user=self.staff,
            name="StaffAlpha",
            scopes=["read", "write", "delete"],
            allowed_groups=[self.group_a],
        )

        # Read detail of mat_ab ([group_a, group_b], folder in group_b):
        # group_b stripped, col_b stripped, folder hidden, mat_b relation stripped, can_manage=False
        detail_resp = self.client.get(f"/api/v1/materials/{self.mat_ab.pk}/", **self._auth(staff_scoped))
        self.assertEqual(detail_resp.status_code, 200)
        data = detail_resp.json()
        self.assertEqual(data["group_ids"], [self.group_a.pk])
        self.assertEqual(sorted(data["collection_ids"]), sorted([self.col_a.pk, self.col_ab.pk]))
        self.assertIsNone(data["folder_id"])
        self.assertIsNone(data["folder"])
        self.assertFalse(data["folder_accessible"])
        self.assertFalse(data["can_manage"])
        rel_targets = {r["target"]["id"] for r in data["relations"]}
        self.assertEqual(rel_targets, {self.mat_a.pk})

        # Write/replace/organize/delete on mat_ab blocked with 403 PERMISSION_DENIED
        patch_resp = self.client.patch(
            f"/api/v1/materials/{self.mat_ab.pk}/",
            data=json.dumps({"expected_updated_at": data["version_token"], "title": "Hijacked"}),
            content_type="application/json",
            **self._auth(staff_scoped),
        )
        self.assertEqual(patch_resp.status_code, 403)
        self.assertEqual(patch_resp.json()["error"]["code"], "PERMISSION_DENIED")

        del_resp = self.client.delete(f"/api/v1/materials/{self.mat_ab.pk}/", **self._auth(staff_scoped))
        self.assertEqual(del_resp.status_code, 403)
        self.assertEqual(del_resp.json()["error"]["code"], "PERMISSION_DENIED")

        org_resp = self.client.post(
            "/api/v1/materials/batch-organize/",
            data=json.dumps(
                {
                    "items": [{"material_id": self.mat_ab.pk, "expected_updated_at": data["version_token"]}],
                    "operations": {"add_tags": ["blocked"]},
                }
            ),
            content_type="application/json",
            **self._auth(staff_scoped),
        )
        self.assertEqual(org_resp.status_code, 403)
        self.assertEqual(org_resp.json()["error"]["code"], "PERMISSION_DENIED")

        # Folder in group_a containing a cross-group material [group_a, group_b]:
        # scoped staff PAT cannot delete or restore that folder (403 PERMISSION_DENIED)
        with override_settings(MEDIA_ROOT=Path(self.tmpdir.name)):
            fld_sub = Folder.objects.create(group=self.group_a, name="SubCross", created_by=self.staff)
            cross_in_a, _ = _create_material(
                title="CrossInA",
                uploaded_by=self.staff,
                groups=[self.group_a, self.group_b],
                folder=fld_sub,
            )
            fld_del = self.client.delete(f"/api/v1/folders/{fld_sub.pk}/", **self._auth(staff_scoped))
            self.assertEqual(fld_del.status_code, 403)
            self.assertEqual(fld_del.json()["error"]["code"], "PERMISSION_DENIED")

            # Unscoped staff deletes fld_sub; scoped staff CANNOT restore it (403 PERMISSION_DENIED)
            _, staff_unscoped = PersonalAccessToken.create_token(
                user=self.staff, name="StaffAll", scopes=["read", "write", "delete"]
            )
            self.assertEqual(
                self.client.delete(f"/api/v1/folders/{fld_sub.pk}/", **self._auth(staff_unscoped)).status_code, 200
            )
            fld_res_blocked = self.client.post(
                f"/api/v1/folders/{fld_sub.pk}/restore/",
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(staff_scoped),
            )
            self.assertEqual(fld_res_blocked.status_code, 403)
            self.assertEqual(fld_res_blocked.json()["error"]["code"], "PERMISSION_DENIED")
            self.assertTrue(can_manage_material(self.staff, cross_in_a))
            self.assertFalse(
                can_manage_material(
                    self.staff,
                    cross_in_a,
                    token=PersonalAccessToken.objects.prefetch_related("allowed_groups").get(name="StaffAlpha"),
                )
            )

    def test_deactivated_scoped_group_fails_closed_for_staff_pat(self):
        tok_obj, staff_inactive_scoped = PersonalAccessToken.create_token(
            user=self.staff,
            name="InactiveOnly",
            scopes=["read", "write"],
            allowed_groups=[self.inactive_group],
        )
        self.assertTrue(tok_obj.is_group_scoped)
        me_resp = self.client.get("/api/v1/me/", **self._auth(staff_inactive_scoped))
        self.assertEqual(me_resp.status_code, 200)
        me_json = me_resp.json()
        self.assertTrue(me_json["token"]["is_group_scoped"])
        self.assertEqual(me_json["token"]["allowed_group_ids"], [])
        self.assertEqual(me_json["accessible_groups"], [])
        self.assertEqual(me_json["accessible_collections"], [])

        list_resp = self.client.get("/api/v1/materials/", **self._auth(staff_inactive_scoped))
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()["items"], [])
        self.assertEqual(
            self.client.get(f"/api/v1/materials/{self.mat_a.pk}/", **self._auth(staff_inactive_scoped)).status_code, 404
        )
        self.assertFalse(can_create(self.staff, self.group_a, token=tok_obj))
        self.assertFalse(can_manage_folder(self.staff, self.folder_a, token=tok_obj))
        self.assertEqual(list(visible_folders(self.staff, token=tok_obj)), [])
        self.assertEqual(list(folder_choices(self.staff, token=tok_obj)), [])
        self.assertEqual(list(accessible_collections(self.staff, token=tok_obj)), [])
        self.assertEqual(list(manageable_groups(self.staff, token=tok_obj)), [])
        self.assertEqual(managed_group_id_set(self.staff, token=tok_obj), set())

    def test_scope_insufficient_vs_permission_denied_distinction(self):
        _, read_only = PersonalAccessToken.create_token(user=self.staff, name="RO", scopes=["read"])
        _, viewer_rw = PersonalAccessToken.create_token(user=self.viewer, name="VRW", scopes=["read", "write"])

        # Missing PAT write scope -> SCOPE_INSUFFICIENT
        r_scope = self.client.post(
            f"/api/v1/projects/{self.public_group.pk}/folders/",
            data=json.dumps({"name": "NoWriteScope"}),
            content_type="application/json",
            **self._auth(read_only),
        )
        self.assertEqual(r_scope.status_code, 403)
        self.assertEqual(r_scope.json()["error"]["code"], "SCOPE_INSUFFICIENT")

        # Has write scope, lacks group create permission -> PERMISSION_DENIED
        r_perm = self.client.post(
            f"/api/v1/projects/{self.public_group.pk}/folders/",
            data=json.dumps({"name": "NoGroupPerm"}),
            content_type="application/json",
            **self._auth(viewer_rw),
        )
        self.assertEqual(r_perm.status_code, 403)
        self.assertEqual(r_perm.json()["error"]["code"], "PERMISSION_DENIED")


class Batch3PasswordChangeAndResetPATRevocationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.staff = User.objects.create_user(username="b3_pw_staff", password="StaffPassword!123", is_staff=True)
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = User.objects.create_user(username="b3_pw_mem", password="StartingPassword!123")
        UserAccountState.objects.create(user=self.member, must_change_password=False)

    def test_admin_reset_member_password_revokes_active_pats_and_logs_audit(self):
        tok1, raw1 = PersonalAccessToken.create_token(user=self.member, name="Active1", scopes=["read"])
        tok2, _ = PersonalAccessToken.create_token(user=self.member, name="Active2", scopes=["read", "write"])
        expired_tok, _ = PersonalAccessToken.create_token(
            user=self.member,
            name="Expired1",
            scopes=["read"],
            expires_at=timezone.now() - timezone.timedelta(days=1),
        )

        self.client.force_login(self.staff)
        get_resp = self.client.get(reverse("reset_member_password", args=[self.member.pk]))
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn("有效 Agent 访问令牌（PAT）立即失效", get_resp.content.decode("utf-8"))

        post_resp = self.client.post(reverse("reset_member_password", args=[self.member.pk]))
        self.assertEqual(post_resp.status_code, 200)
        new_pw = post_resp.context["credentials"]["password"]
        self.assertEqual(post_resp.context["credentials"]["revoked_token_count"], 2)

        tok1.refresh_from_db()
        tok2.refresh_from_db()
        expired_tok.refresh_from_db()
        self.assertTrue(tok1.is_revoked)
        self.assertTrue(tok2.is_revoked)
        self.assertFalse(expired_tok.is_revoked)

        force_audit = AuditLog.objects.filter(
            actor=self.staff, action="token.force_revoke", object_id=str(self.member.pk)
        ).first()
        self.assertIsNotNone(force_audit)
        self.assertEqual(force_audit.details["reason"], "password_reset")
        self.assertEqual(force_audit.details["revoked_count"], 2)

        pw_audit = AuditLog.objects.filter(
            actor=self.staff, action="account.password.reset", object_id=str(self.member.pk)
        ).first()
        self.assertIsNotNone(pw_audit)
        self.assertEqual(pw_audit.details["revoked_token_count"], 2)
        self.assertEqual(sorted(pw_audit.details["revoked_token_ids"]), sorted([tok1.pk, tok2.pk]))
        self.assertEqual(sorted(pw_audit.details["revoked_token_prefixes"]), sorted([tok1.prefix, tok2.prefix]))

        # Member completes first_password_change; old PAT remains revoked (401 token_revoked)
        mem_client = Client()
        mem_client.post(reverse("login"), {"username": self.member.username, "password": new_pw})
        chg_get = mem_client.get(reverse("first_password_change"))
        self.assertEqual(chg_get.status_code, 200)
        self.assertIn('name="revoke_existing_tokens_present" value="1"', chg_get.content.decode("utf-8"))
        self.assertIn("checkbox-field", chg_get.content.decode("utf-8"))

        chg_post = mem_client.post(
            reverse("first_password_change"),
            {
                "old_password": new_pw,
                "new_password1": "FinalPassword!999",
                "new_password2": "FinalPassword!999",
                "revoke_existing_tokens_present": "1",
                "revoke_existing_tokens": "on",
            },
        )
        self.assertRedirects(chg_post, reverse("home"))

        api_resp = self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw1}")
        self.assertEqual(api_resp.status_code, 401)
        self.assertEqual(api_resp.json()["error"]["details"]["reason"], "token_revoked")

    def test_personal_password_change_checked_vs_unchecked_and_legacy_post(self):
        self.assertIsInstance(TeamInfoPasswordChangeForm(self.member), TeamInfoPasswordChangeForm)
        self.client.force_login(self.member)

        # 1. Unchecked in browser UI (revoke_existing_tokens_present="1" without checkbox) -> keeps PAT!
        tok_keep, raw_keep = PersonalAccessToken.create_token(user=self.member, name="KeepPAT", scopes=["read"])
        resp_keep = self.client.post(
            reverse("personal_settings"),
            {
                "section": "password",
                "old_password": "StartingPassword!123",
                "new_password1": "SecondPassword!456",
                "new_password2": "SecondPassword!456",
                "revoke_existing_tokens_present": "1",
            },
        )
        self.assertRedirects(resp_keep, reverse("personal_settings"))
        tok_keep.refresh_from_db()
        self.assertFalse(tok_keep.is_revoked)
        self.assertEqual(self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_keep}").status_code, 200)

        keep_audit = (
            AuditLog.objects.filter(actor=self.member, action="account.password.changed").order_by("-pk").first()
        )
        self.assertIsNotNone(keep_audit)
        self.assertFalse(keep_audit.details["revoke_existing_tokens"])
        self.assertEqual(keep_audit.details["revoked_token_count"], 0)

        # 2. Checked in browser UI -> revokes PAT!
        resp_revoke = self.client.post(
            reverse("personal_settings"),
            {
                "section": "password",
                "old_password": "SecondPassword!456",
                "new_password1": "ThirdPassword!789",
                "new_password2": "ThirdPassword!789",
                "revoke_existing_tokens_present": "1",
                "revoke_existing_tokens": "on",
            },
        )
        self.assertRedirects(resp_revoke, reverse("personal_settings"))
        tok_keep.refresh_from_db()
        self.assertTrue(tok_keep.is_revoked)
        self.assertEqual(self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_keep}").status_code, 401)

        # 3. Legacy POST without revoke_existing_tokens_present -> defaults to revoking active PATs!
        tok_legacy, raw_legacy = PersonalAccessToken.create_token(user=self.member, name="LegacyPAT", scopes=["read"])
        resp_legacy = self.client.post(
            reverse("personal_settings"),
            {
                "section": "password",
                "old_password": "ThirdPassword!789",
                "new_password1": "FourthPassword!012",
                "new_password2": "FourthPassword!012",
            },
        )
        self.assertRedirects(resp_legacy, reverse("personal_settings"))
        tok_legacy.refresh_from_db()
        self.assertTrue(tok_legacy.is_revoked)
        self.assertEqual(self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_legacy}").status_code, 401)


class Batch3CLIIntegrationTests(LiveServerTestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        self.staff = User.objects.create_user(username="cli_b3_staff", password="Password123!", is_staff=True)
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = User.objects.create_user(username="cli_b3_member", password="Password123!")
        UserAccountState.objects.create(user=self.member, must_change_password=False)

        self.priv_group = ArchiveGroup.objects.create(name="CLI B3 Private", is_public=False)
        self.priv_group.members.add(self.member)
        self.pub_group = ArchiveGroup.objects.create(name="CLI B3 Public", is_public=True)
        self.pub_group.members.add(self.member)
        self.other_group = ArchiveGroup.objects.create(name="CLI B3 Secret", is_public=False)

        self.priv_folder = Folder.objects.create(group=self.priv_group, name="PrivDir", created_by=self.member)
        with override_settings(MEDIA_ROOT=Path(self.tmpdir.name)):
            self.mat_priv, self.ver_priv = _create_material(
                title="CLI Priv Material",
                uploaded_by=self.staff,
                groups=[self.priv_group],
                folder=self.priv_folder,
                content=b"cli-priv-bytes",
                file_name="priv.txt",
            )
            self.mat_secret, self.ver_secret = _create_material(
                title="CLI Secret Material",
                uploaded_by=self.staff,
                groups=[self.other_group],
                content=b"cli-secret-bytes",
                file_name="secret.txt",
            )

        _, self.member_rw = PersonalAccessToken.create_token(user=self.member, name="MemRW", scopes=["read", "write"])
        _, self.member_ro = PersonalAccessToken.create_token(
            user=self.member,
            name="MemRO",
            scopes=["read"],
            allowed_groups=[self.priv_group],
        )

    def _run_cli(self, args: list[str], *, token: str, url: str | None = None):
        env = dict(os.environ)
        env["TEAMINFO_URL"] = url or self.live_server_url
        env["TEAMINFO_TOKEN"] = token
        env["TEAMINFO_CONFIG"] = str(Path(self.tmpdir.name) / "nonexistent-cfg.json")
        return subprocess.run(
            [sys.executable, str(CLI_PATH), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def test_cli_check_hash_confirm_public_whoami_and_403_hints(self):
        # 1. check-hash with local file + --sha256 (matching + secret concealed)
        local_match = Path(self.tmpdir.name) / "dup.txt"
        local_match.write_bytes(b"cli-priv-bytes")
        res_chk = self._run_cli(
            ["check-hash", str(local_match), "--sha256", self.ver_secret.sha256, "--json"],
            token=self.member_rw,
        )
        self.assertEqual(res_chk.returncode, 0, res_chk.stderr)
        chk_data = json.loads(res_chk.stdout)
        self.assertTrue(chk_data["has_duplicates"])
        self.assertEqual(chk_data["duplicate_count"], 1)
        self.assertTrue(chk_data["results"][0]["duplicate"])
        self.assertFalse(chk_data["results"][1]["duplicate"])

        # check-hash --table output
        res_tbl = self._run_cli(["check-hash", str(local_match), "--table"], token=self.member_rw)
        self.assertEqual(res_tbl.returncode, 0, res_tbl.stderr)
        self.assertIn("SHA256", res_tbl.stdout)
        self.assertIn(self.ver_priv.sha256[:16], res_tbl.stdout)

        # Invalid hex -> exit 2
        res_bad = self._run_cli(["check-hash", "--sha256", "not-hex"], token=self.member_rw)
        self.assertEqual(res_bad.returncode, 2)

        # 2. --confirm-public on upload / update / organize / bib-import
        with override_settings(MEDIA_ROOT=Path(self.tmpdir.name), DEV_SYNC_FILE_PROCESSING=True):
            up_file = Path(self.tmpdir.name) / "pub_new.txt"
            up_file.write_bytes(b"unique-public-upload-payload")
            res_up_blocked = self._run_cli(
                ["upload", str(up_file), "--group", str(self.pub_group.pk)],
                token=self.member_rw,
            )
            self.assertEqual(res_up_blocked.returncode, 2)
            self.assertIn("--confirm-public", res_up_blocked.stderr)

            res_up_ok = self._run_cli(
                ["upload", str(up_file), "--group", str(self.pub_group.pk), "--confirm-public", "--json"],
                token=self.member_rw,
            )
            self.assertEqual(res_up_ok.returncode, 0, res_up_ok.stderr)
            self.assertEqual(json.loads(res_up_ok.stdout)["created_count"], 1)

            # bib-import --confirm-public
            bib_file = Path(self.tmpdir.name) / "refs.bib"
            bib_file.write_text("@article{p2026, title={Pub Confirm Paper}, year={2026}}\n", encoding="utf-8")
            res_bib_blocked = self._run_cli(
                ["bib-import", str(bib_file), "--group", str(self.pub_group.pk)],
                token=self.member_rw,
            )
            self.assertEqual(res_bib_blocked.returncode, 2)
            self.assertIn("--confirm-public", res_bib_blocked.stderr)

            res_bib_ok = self._run_cli(
                ["bib-import", str(bib_file), "--group", str(self.pub_group.pk), "--confirm-public", "--json"],
                token=self.member_rw,
            )
            self.assertEqual(res_bib_ok.returncode, 0, res_bib_ok.stderr)
            self.assertEqual(json.loads(res_bib_ok.stdout)["imported_count"], 1)

            # update & organize --confirm-public (using a member-owned private material)
            mem_mat, _ = _create_material(
                title="Member Private For Public",
                uploaded_by=self.member,
                groups=[self.priv_group],
                content=b"member-priv-for-pub",
            )
            res_upd_blocked = self._run_cli(
                [
                    "update",
                    str(mem_mat.pk),
                    "--expected-updated-at",
                    _version_token(mem_mat.updated_at),
                    "--group",
                    str(self.priv_group.pk),
                    "--group",
                    str(self.pub_group.pk),
                ],
                token=self.member_rw,
            )
            self.assertEqual(res_upd_blocked.returncode, 2)
            self.assertIn("--confirm-public", res_upd_blocked.stderr)

            res_upd_ok = self._run_cli(
                [
                    "update",
                    str(mem_mat.pk),
                    "--expected-updated-at",
                    _version_token(mem_mat.updated_at),
                    "--group",
                    str(self.priv_group.pk),
                    "--group",
                    str(self.pub_group.pk),
                    "--confirm-public",
                    "--json",
                ],
                token=self.member_rw,
            )
            self.assertEqual(res_upd_ok.returncode, 0, res_upd_ok.stderr)
            self.assertIn(self.pub_group.pk, json.loads(res_upd_ok.stdout)["group_ids"])

            mem_mat2, _ = _create_material(
                title="Member Private Organize",
                uploaded_by=self.member,
                groups=[self.priv_group],
                content=b"member-priv-for-org",
            )
            res_org_blocked = self._run_cli(
                [
                    "organize",
                    "--item",
                    f"{mem_mat2.pk}:{_version_token(mem_mat2.updated_at)}",
                    "--add-groups",
                    str(self.pub_group.pk),
                ],
                token=self.member_rw,
            )
            self.assertEqual(res_org_blocked.returncode, 2)
            self.assertIn("--confirm-public", res_org_blocked.stderr)

            res_org_ok = self._run_cli(
                [
                    "organize",
                    "--item",
                    f"{mem_mat2.pk}:{_version_token(mem_mat2.updated_at)}",
                    "--add-groups",
                    str(self.pub_group.pk),
                    "--confirm-public",
                    "--json",
                ],
                token=self.member_rw,
            )
            self.assertEqual(res_org_ok.returncode, 0, res_org_ok.stderr)
            self.assertEqual(json.loads(res_org_ok.stdout)["updated_count"], 1)

        # 3. whoami surfaces token group scoping
        res_who = self._run_cli(["whoami", "--json"], token=self.member_ro)
        self.assertEqual(res_who.returncode, 0, res_who.stderr)
        who_data = json.loads(res_who.stdout)
        self.assertTrue(who_data["is_group_scoped"])
        self.assertEqual(who_data["allowed_group_ids"], [self.priv_group.pk])

        # 4. PERMISSION_DENIED vs SCOPE_INSUFFICIENT both exit 3 with distinct human hints
        res_scope = self._run_cli(["folder", "create", str(self.priv_group.pk), "NoScope"], token=self.member_ro)
        self.assertEqual(res_scope.returncode, 3)
        self.assertIn("SCOPE_INSUFFICIENT", res_scope.stderr)
        self.assertIn("lacks required token scope", res_scope.stderr)

        res_perm = self._run_cli(
            [
                "update",
                str(self.mat_priv.pk),
                "--expected-updated-at",
                _version_token(self.mat_priv.updated_at),
                "--title",
                "Denied",
            ],
            token=self.member_rw,
        )
        self.assertEqual(res_perm.returncode, 3)
        self.assertIn("PERMISSION_DENIED", res_perm.stderr)
        self.assertIn("allowed_groups", res_perm.stderr)

    def test_cli_check_hash_chunks_over_200_hashes(self):
        received_counts = []

        class MockCheckHashHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                hashes = body.get("hashes", [])
                received_counts.append(len(hashes))
                resp = {
                    "results": [{"sha256": h, "duplicate": False, "matches": []} for h in hashes],
                    "has_duplicates": False,
                    "duplicate_count": 0,
                }
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format, *args):
                return

        class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        hashes_arg = ",".join(f"{i:064x}" for i in range(205))
        with ReusableTCPServer(("127.0.0.1", 0), MockCheckHashHandler) as srv:
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                res = self._run_cli(
                    ["check-hash", "--sha256", hashes_arg, "--json"],
                    token=self.member_rw,
                    url=base_url,
                )
            finally:
                srv.shutdown()

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(received_counts, [200, 5])
        payload = json.loads(res.stdout)
        self.assertEqual(len(payload["results"]), 205)
        self.assertFalse(payload["has_duplicates"])
