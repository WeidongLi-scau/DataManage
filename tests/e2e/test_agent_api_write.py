"""Opaque-box E2E tests for Agent API `/api/v1/` write, batch, collaboration, and soft-delete endpoints.

Covers F6–F10, F13, and F20–F25 across Tiers 1–4.
"""

from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import os
import re
import unittest
from urllib.parse import urljoin

import requests

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_pdf_bytes,
    make_text_bytes,
    seed_in_subprocess_db,
)

ensure_e2e_django()

_PAT_SECRET_RE = re.compile(r"\b(ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{24,})\b")


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "form":
            self._cur = {"action": amap.get("action", ""), "method": amap.get("method", "get").lower(), "inputs": []}
        elif self._cur is not None and tag_l == "input":
            self._cur["inputs"].append(
                {
                    "name": amap.get("name", ""),
                    "type": amap.get("type", "text").lower(),
                    "value": amap.get("value", ""),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form" and self._cur is not None:
            self.forms.append(self._cur)
            self._cur = None


def _is_pat_create_form(form: dict) -> bool:
    if form["method"] != "post":
        return False
    non_csrf_hidden = [
        i["value"].lower() for i in form["inputs"] if i["type"] == "hidden" and i["name"] != "csrfmiddlewaretoken"
    ]
    if any("revoke" in val for val in non_csrf_hidden) or "revoke" in form["action"].lower():
        return False
    return any(i["name"] == "scopes" for i in form["inputs"]) or any("pat" in val for val in non_csrf_hidden)


def _create_pat_via_ui(
    server: LiveE2EServer,
    username: str,
    *,
    name: str,
    scopes: tuple[str, ...] = ("read", "write", "delete"),
) -> str:
    client = server.make_client()
    try:
        client.login(username, DEFAULT_E2E_PASSWORD, expect_success=True)
        page_path = "/account/"
        resp = client.get(page_path)
        parser = _FormParser()
        parser.feed(resp.text)
        pat_form = next((f for f in parser.forms if _is_pat_create_form(f)), None)
        if pat_form is None:
            page_path = "/account/agent-skill/"
            resp = client.get(page_path)
            parser = _FormParser()
            parser.feed(resp.text)
            pat_form = next((f for f in parser.forms if _is_pat_create_form(f)), None)
        assert pat_form is not None, "PAT creation form not found on /account/ or /account/agent-skill/"
        data: dict[str, str | list[str]] = {}
        name_field = "name"
        scope_field = "scopes"
        for inp in pat_form["inputs"]:
            fname = inp["name"]
            if not fname or fname == "csrfmiddlewaretoken":
                continue
            if inp["type"] == "hidden":
                data[fname] = inp["value"]
            elif inp["type"] in ("text", "search") and ("name" in fname or "label" in fname):
                name_field = fname
            elif inp["type"] == "checkbox" and "scope" in fname:
                scope_field = fname
        data[name_field] = name
        data[scope_field] = list(scopes)
        action = pat_form["action"] or page_path
        post_path = urljoin(page_path, action)
        if post_path.startswith("http"):
            post_path = "/" + post_path.split("/", 3)[3]
        post_resp = client.post(post_path, data=data, csrf_from=page_path)
        match = _PAT_SECRET_RE.search(post_resp.text)
        assert match is not None, f"Expected ti_pat_ secret in {post_path} response"
        return match.group(1)
    finally:
        client.close()


def _assert_error(
    test_case: unittest.TestCase,
    resp: requests.Response,
    *,
    status: int,
    code: str,
) -> dict:
    test_case.assertEqual(resp.status_code, status, f"Expected {status}, got {resp.status_code}: {resp.text[:300]}")
    test_case.assertIn("application/json", resp.headers.get("Content-Type", ""))
    body = resp.json()
    test_case.assertEqual(body["error"]["code"], code)
    test_case.assertIsInstance(body["error"]["details"], dict)
    return body


class AgentApiUploadReplaceAndOptimisticLockTests(unittest.TestCase):
    """Tiers 1–2 coverage for check-hash, upload, replace, PATCH optimistic locking, and batch-organize."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.cache import cache

        cache.clear()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.alice = SeedFactory.create_user("api_w_alice", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.bob = SeedFactory.create_user("api_w_bob", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.outsider = SeedFactory.create_user(
            "api_w_outsider", password=DEFAULT_E2E_PASSWORD, must_change_password=False
        )
        cls.grp = SeedFactory.create_group(
            "Write Lab", members=[cls.alice, cls.bob], managers=[cls.alice], created_by=cls.alice
        )
        cls.priv_grp = SeedFactory.create_group("Secret Write Lab", members=[cls.outsider], created_by=cls.outsider)
        cls.cat = SeedFactory.create_category("Technical Report")
        cls.col = SeedFactory.create_collection("2026 Drafts", groups=[cls.grp], created_by=cls.alice)
        cls.folder_a = SeedFactory.create_folder(cls.grp, "Folder A", created_by=cls.alice)
        cls.folder_b = SeedFactory.create_folder(cls.grp, "Folder B", created_by=cls.alice)

        cls.secret_bytes = b"Top secret bytes only in private group."
        cls.secret_sha = hashlib.sha256(cls.secret_bytes).hexdigest()
        cls.secret_mat, _ = SeedFactory.create_material_with_version(
            title="Secret Group Doc",
            uploaded_by=cls.outsider,
            groups=[cls.priv_grp],
            file_name="secret.txt",
            file_bytes=cls.secret_bytes,
            extracted_text="secret",
        )

        cls.token_alice = _create_pat_via_ui(cls.server, cls.alice.username, name="Alice Write PAT")
        cls.token_bob = _create_pat_via_ui(cls.server, cls.bob.username, name="Bob Write PAT")

    @classmethod
    def tearDownClass(cls) -> None:
        from django.core.cache import cache

        cls.server.stop()
        cache.clear()
        super().tearDownClass()

    def test_tier1_and_tier2_check_hash_and_upload_dry_run_duplicate_and_payload_limit(self) -> None:
        from library.models import AuditLog, Material

        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.token_alice}"}
        pdf_bytes = make_pdf_bytes("Unique Agent Upload v1")
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

        # 1) check-hash for unknown SHA-256 -> has_duplicates=false
        chk_new = requests.post(
            f"{base}/api/v1/materials/check-hash/",
            headers=h,
            json={"sha256": pdf_sha},
            timeout=10,
        )
        self.assertEqual(chk_new.status_code, 200)
        self.assertFalse(chk_new.json()["has_duplicates"])
        self.assertFalse(chk_new.json()["results"][0]["duplicate"])

        # 2) check-hash for SHA-256 belonging ONLY to private group -> has_duplicates=false (concealment!)
        chk_priv = requests.post(
            f"{base}/api/v1/materials/check-hash/",
            headers=h,
            json={"sha256": self.secret_sha},
            timeout=10,
        )
        self.assertEqual(chk_priv.status_code, 200)
        self.assertFalse(chk_priv.json()["has_duplicates"])
        self.assertFalse(chk_priv.json()["results"][0]["duplicate"])

        # 3) upload dry_run=true validates without creating Material in DB
        before_count = Material.objects.count()
        dry = requests.post(
            f"{base}/api/v1/materials/upload/",
            headers=h,
            data={"title": "Dry Run Paper", "group_ids": str(self.grp.pk), "dry_run": "true"},
            files={"file": ("dry_run.pdf", pdf_bytes, "application/pdf")},
            timeout=15,
        )
        self.assertEqual(dry.status_code, 200)
        self.assertTrue(dry.json().get("dry_run"))
        self.assertEqual(Material.objects.count(), before_count)

        # 4) Real upload -> 201, Material + v1 created, AuditLog attributed
        real_up = requests.post(
            f"{base}/api/v1/materials/upload/",
            headers=h,
            data={
                "title": "Real Agent Upload",
                "group_ids": str(self.grp.pk),
                "folder_id": str(self.folder_a.pk),
                "tags": "agent,pdf",
            },
            files={"file": ("agent_paper.pdf", pdf_bytes, "application/pdf")},
            timeout=15,
        )
        self.assertIn(real_up.status_code, (200, 201))
        up_json = real_up.json()
        item = up_json["items"][0]
        mat_id = item["id"]
        self.assertTrue(bool(item.get("version_token")))
        self.assertEqual(item["folder_id"], self.folder_a.pk)

        prefix = "_".join(self.token_alice.split("_")[:3])
        up_audit = AuditLog.objects.filter(actor=self.alice, action="material.upload", object_id=str(mat_id)).first()
        self.assertIsNotNone(up_audit)
        assert up_audit is not None
        self.assertEqual(up_audit.details.get("source"), "agent_api")
        self.assertEqual(up_audit.details.get("token_prefix"), prefix)

        # 5) check-hash now reports has_duplicates=true for accessible duplicate
        chk_dup = requests.post(
            f"{base}/api/v1/materials/check-hash/",
            headers=h,
            json={"sha256": pdf_sha},
            timeout=10,
        )
        self.assertEqual(chk_dup.status_code, 200)
        self.assertTrue(chk_dup.json()["has_duplicates"])
        self.assertTrue(chk_dup.json()["results"][0]["duplicate"])

        # 6) Duplicate upload without force/allow_duplicate -> 409 HASH_DUPLICATE
        dup_up = requests.post(
            f"{base}/api/v1/materials/upload/",
            headers=h,
            data={"title": "Dup Agent Upload", "group_ids": str(self.grp.pk)},
            files={"file": ("dup.pdf", pdf_bytes, "application/pdf")},
            timeout=15,
        )
        _assert_error(self, dup_up, status=409, code="HASH_DUPLICATE")

        # 7) Unauthorized group upload -> 404 NOT_FOUND
        priv_up = requests.post(
            f"{base}/api/v1/materials/upload/",
            headers=h,
            data={"title": "Priv Upload", "group_ids": str(self.priv_grp.pk)},
            files={"file": ("priv.txt", b"no access", "text/plain")},
            timeout=10,
        )
        _assert_error(self, priv_up, status=404, code="NOT_FOUND")

        # 8) Oversized payload -> 413 PAYLOAD_TOO_LARGE
        with LiveE2EServer(isolated=True, max_upload_size=256) as small_srv:
            s_user = SeedFactory.create_user("small_up_u", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
            s_grp = SeedFactory.create_group("Small Limit Grp", members=[s_user], created_by=s_user)
            s_tok = _create_pat_via_ui(small_srv, s_user.username, name="Small Limit PAT")
            too_big = requests.post(
                f"{small_srv.base_url}/api/v1/materials/upload/",
                headers={"Authorization": f"Bearer {s_tok}"},
                data={"title": "Too Big", "group_ids": str(s_grp.pk)},
                files={"file": ("big.txt", b"X" * 1024, "text/plain")},
                timeout=10,
            )
            _assert_error(self, too_big, status=413, code="PAYLOAD_TOO_LARGE")

    def test_tier1_and_tier2_replace_and_patch_optimistic_locking(self) -> None:
        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.token_alice}"}
        mat, _ = SeedFactory.create_material_with_version(
            title="Lock Target Paper",
            uploaded_by=self.alice,
            groups=[self.grp],
            folder=self.folder_a,
            file_name="v1.txt",
            file_bytes=make_text_bytes("Lock v1 content"),
            extracted_text="Lock v1 content",
        )
        detail = requests.get(f"{base}/api/v1/materials/{mat.pk}/", headers=h, timeout=10).json()
        v1_token = detail["version_token"]

        # 1) Missing expected_updated_at on PATCH -> 409 CONFLICT_OPTIMISTIC_LOCK + details.latest
        r_missing = requests.patch(
            f"{base}/api/v1/materials/{mat.pk}/",
            headers=h,
            json={"title": "Missing Lock"},
            timeout=10,
        )
        err_missing = _assert_error(self, r_missing, status=409, code="CONFLICT_OPTIMISTIC_LOCK")
        self.assertIn("latest", err_missing["error"]["details"])
        self.assertEqual(err_missing["error"]["details"]["latest"]["version_token"], v1_token)

        # 2) Valid PATCH updates metadata and rotates version_token
        r_ok = requests.patch(
            f"{base}/api/v1/materials/{mat.pk}/",
            headers=h,
            json={
                "expected_updated_at": v1_token,
                "title": "Lock Target Updated",
                "tags": "locked,updated",
                "category_id": self.cat.pk,
            },
            timeout=10,
        )
        self.assertEqual(r_ok.status_code, 200)
        v2_token = r_ok.json()["version_token"]
        self.assertNotEqual(v2_token, v1_token)
        self.assertEqual(r_ok.json()["title"], "Lock Target Updated")
        self.assertEqual(r_ok.json()["category_id"], self.cat.pk)

        # 3) Stale expected_updated_at on PATCH -> 409 + latest snapshot
        r_stale = requests.patch(
            f"{base}/api/v1/materials/{mat.pk}/",
            headers=h,
            json={"expected_updated_at": v1_token, "title": "Stale Overwrite"},
            timeout=10,
        )
        err_stale = _assert_error(self, r_stale, status=409, code="CONFLICT_OPTIMISTIC_LOCK")
        self.assertEqual(err_stale["error"]["details"]["latest"]["title"], "Lock Target Updated")
        self.assertEqual(err_stale["error"]["details"]["latest"]["version_token"], v2_token)

        # 4) Replace file: stale lock -> 409; valid lock -> creates v2 preserving v1 history
        r_rep_stale = requests.post(
            f"{base}/api/v1/materials/{mat.pk}/replace/",
            headers=h,
            data={"expected_updated_at": v1_token},
            files={"file": ("v2.txt", b"New version v2 bytes", "text/plain")},
            timeout=10,
        )
        _assert_error(self, r_rep_stale, status=409, code="CONFLICT_OPTIMISTIC_LOCK")

        r_rep_ok = requests.post(
            f"{base}/api/v1/materials/{mat.pk}/replace/",
            headers=h,
            data={"expected_updated_at": v2_token},
            files={"file": ("v2.txt", b"New version v2 bytes", "text/plain")},
            timeout=10,
        )
        self.assertEqual(r_rep_ok.status_code, 200)
        after_detail = requests.get(f"{base}/api/v1/materials/{mat.pk}/", headers=h, timeout=10).json()
        self.assertEqual(len(after_detail["versions"]), 2)

        # 5) Unauthorized material PATCH/replace -> 404 NOT_FOUND
        r_priv = requests.patch(
            f"{base}/api/v1/materials/{self.secret_mat.pk}/",
            headers=h,
            json={"expected_updated_at": "1", "title": "Hack"},
            timeout=10,
        )
        _assert_error(self, r_priv, status=404, code="NOT_FOUND")

    def test_tier1_and_tier2_batch_organize_dry_run_commit_and_atomic_rollback(self) -> None:
        from library.models import Material

        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.token_alice}"}
        m1, _ = SeedFactory.create_material_with_version(
            title="Batch Item 1", uploaded_by=self.alice, groups=[self.grp], folder=self.folder_a, file_name="b1.txt"
        )
        m2, _ = SeedFactory.create_material_with_version(
            title="Batch Item 2", uploaded_by=self.alice, groups=[self.grp], folder=self.folder_a, file_name="b2.txt"
        )
        t1 = requests.get(f"{base}/api/v1/materials/{m1.pk}/", headers=h, timeout=10).json()["version_token"]
        t2 = requests.get(f"{base}/api/v1/materials/{m2.pk}/", headers=h, timeout=10).json()["version_token"]

        # 1) dry_run=true does not mutate DB
        dry = requests.post(
            f"{base}/api/v1/materials/batch-organize/",
            headers=h,
            json={
                "dry_run": True,
                "operations": {
                    "folder_id": self.folder_b.pk,
                    "add_tags": ["batch-tag"],
                },
                "items": [
                    {"material_id": m1.pk, "expected_updated_at": t1},
                    {"material_id": m2.pk, "expected_updated_at": t2},
                ],
            },
            timeout=10,
        )
        self.assertEqual(dry.status_code, 200)
        self.assertTrue(dry.json().get("dry_run"))
        m1.refresh_from_db()
        self.assertEqual(m1.folder_id, self.folder_a.pk)

        # 2) Partial conflict -> entire transaction rolls back atomically!
        conflict = requests.post(
            f"{base}/api/v1/materials/batch-organize/",
            headers=h,
            json={
                "dry_run": False,
                "operations": {
                    "folder_id": self.folder_b.pk,
                    "add_tags": ["should-rollback"],
                },
                "items": [
                    {"material_id": m1.pk, "expected_updated_at": t1},
                    {"material_id": m2.pk, "expected_updated_at": "0"},
                ],
            },
            timeout=10,
        )
        _assert_error(self, conflict, status=409, code="CONFLICT_OPTIMISTIC_LOCK")
        m1.refresh_from_db()
        m2.refresh_from_db()
        self.assertEqual(m1.folder_id, self.folder_a.pk)
        self.assertNotIn("should-rollback", m1.tags)

        # 3) Unauthorized secret_mat in batch -> 404 NOT_FOUND & rollback
        unauth = requests.post(
            f"{base}/api/v1/materials/batch-organize/",
            headers=h,
            json={
                "dry_run": False,
                "operations": {
                    "folder_id": self.folder_b.pk,
                },
                "items": [
                    {"material_id": m1.pk, "expected_updated_at": t1},
                    {"material_id": self.secret_mat.pk, "expected_updated_at": "1"},
                ],
            },
            timeout=10,
        )
        _assert_error(self, unauth, status=404, code="NOT_FOUND")
        m1.refresh_from_db()
        self.assertEqual(m1.folder_id, self.folder_a.pk)

        # 4) Valid atomic commit
        commit = requests.post(
            f"{base}/api/v1/materials/batch-organize/",
            headers=h,
            json={
                "dry_run": False,
                "operations": {
                    "folder_id": self.folder_b.pk,
                    "category_id": self.cat.pk,
                    "add_collection_ids": [self.col.pk],
                    "add_tags": ["reorganized"],
                },
                "items": [
                    {"material_id": m1.pk, "expected_updated_at": t1},
                    {"material_id": m2.pk, "expected_updated_at": t2},
                ],
            },
            timeout=10,
        )
        self.assertEqual(commit.status_code, 200)
        for pk in (m1.pk, m2.pk):
            mat_obj = Material.objects.get(pk=pk)
            self.assertEqual(mat_obj.folder_id, self.folder_b.pk)
            self.assertEqual(mat_obj.category_id, self.cat.pk)
            self.assertTrue(mat_obj.collections.filter(pk=self.col.pk).exists())
            self.assertIn("reorganized", mat_obj.tags)


class AgentApiFoldersWorkspaceCollabAndSoftDeleteTests(unittest.TestCase):
    """Tiers 1–4 coverage for folders, stars, filters, annotations, relations, import-bib, soft-delete/restore."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.cache import cache

        cache.clear()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.alice = SeedFactory.create_user("collab_alice", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.bob = SeedFactory.create_user("collab_bob", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.outsider = SeedFactory.create_user(
            "collab_outsider", password=DEFAULT_E2E_PASSWORD, must_change_password=False
        )
        cls.grp = SeedFactory.create_group(
            "Collab Group", members=[cls.alice, cls.bob], managers=[cls.alice], created_by=cls.alice
        )
        cls.priv_grp = SeedFactory.create_group("Collab Secret", members=[cls.outsider], created_by=cls.outsider)
        cls.folder_root = SeedFactory.create_folder(cls.grp, "Root Folder", created_by=cls.alice)
        cls.mat1, cls.mat1_v1 = SeedFactory.create_material_with_version(
            title="Primary Paper", uploaded_by=cls.alice, groups=[cls.grp], folder=cls.folder_root, file_name="p1.txt"
        )
        cls.mat2, _ = SeedFactory.create_material_with_version(
            title="Companion Dataset", uploaded_by=cls.bob, groups=[cls.grp], folder=cls.folder_root, file_name="d1.txt"
        )
        cls.mat_secret, _ = SeedFactory.create_material_with_version(
            title="Secret Vault Doc", uploaded_by=cls.outsider, groups=[cls.priv_grp], file_name="sec.txt"
        )

        cls.alice_tok = _create_pat_via_ui(cls.server, cls.alice.username, name="Alice Collab")
        cls.bob_tok = _create_pat_via_ui(cls.server, cls.bob.username, name="Bob Collab")
        cls.alice_rw_only = _create_pat_via_ui(
            cls.server, cls.alice.username, name="Alice RW Only", scopes=("read", "write")
        )

    @classmethod
    def tearDownClass(cls) -> None:
        from django.core.cache import cache

        cls.server.stop()
        cache.clear()
        super().tearDownClass()

    def test_tier1_and_tier2_folder_crud_and_optimistic_lock(self) -> None:
        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.alice_tok}"}

        # Create root & child folders
        f1 = requests.post(
            f"{base}/api/v1/projects/{self.grp.pk}/folders/",
            headers=h,
            json={"name": "Optics 2026"},
            timeout=10,
        )
        self.assertEqual(f1.status_code, 201)
        f1_id = f1.json()["id"]
        f1_tok = f1.json()["version_token"]

        f_child = requests.post(
            f"{base}/api/v1/projects/{self.grp.pk}/folders/",
            headers=h,
            json={"name": "Sub-Beam", "parent_id": f1_id},
            timeout=10,
        )
        self.assertEqual(f_child.status_code, 201)
        self.assertEqual(f_child.json()["parent_id"], f1_id)
        f_child_id = f_child.json()["id"]

        # Duplicate sibling & invalid names -> 400 VALIDATION_ERROR; private group -> 404
        _assert_error(
            self,
            requests.post(
                f"{base}/api/v1/projects/{self.grp.pk}/folders/",
                headers=h,
                json={"name": "Optics 2026"},
                timeout=10,
            ),
            status=400,
            code="VALIDATION_ERROR",
        )
        for bad_name in ("..", "bad/slash", ""):
            _assert_error(
                self,
                requests.post(
                    f"{base}/api/v1/projects/{self.grp.pk}/folders/",
                    headers=h,
                    json={"name": bad_name},
                    timeout=10,
                ),
                status=400,
                code="VALIDATION_ERROR",
            )
        _assert_error(
            self,
            requests.post(
                f"{base}/api/v1/projects/{self.priv_grp.pk}/folders/",
                headers=h,
                json={"name": "Forbidden"},
                timeout=10,
            ),
            status=404,
            code="NOT_FOUND",
        )

        # PATCH folder optimistic lock & cycle prevention
        _assert_error(
            self,
            requests.patch(f"{base}/api/v1/folders/{f1_id}/", headers=h, json={"name": "NoLock"}, timeout=10),
            status=409,
            code="CONFLICT_OPTIMISTIC_LOCK",
        )
        _assert_error(
            self,
            requests.patch(
                f"{base}/api/v1/folders/{f1_id}/",
                headers=h,
                json={"expected_updated_at": f1_tok, "parent_id": f_child_id},
                timeout=10,
            ),
            status=400,
            code="VALIDATION_ERROR",
        )
        f_renamed = requests.patch(
            f"{base}/api/v1/folders/{f1_id}/",
            headers=h,
            json={"expected_updated_at": f1_tok, "name": "Optics 2026 Renamed"},
            timeout=10,
        )
        self.assertEqual(f_renamed.status_code, 200)
        self.assertEqual(f_renamed.json()["name"], "Optics 2026 Renamed")

    def test_tier1_and_tier2_star_saved_filter_annotation_relation_and_bib_import(self) -> None:
        from library.models import Material

        base = self.server.base_url
        h_alice = {"Authorization": f"Bearer {self.alice_tok}"}
        h_bob = {"Authorization": f"Bearer {self.bob_tok}"}

        # 1) Star & Unstar
        self.assertEqual(
            requests.post(f"{base}/api/v1/materials/{self.mat1.pk}/star/", headers=h_alice, timeout=10).status_code, 200
        )
        self.assertEqual(
            requests.delete(f"{base}/api/v1/materials/{self.mat1.pk}/star/", headers=h_alice, timeout=10).status_code,
            200,
        )
        _assert_error(
            self,
            requests.post(f"{base}/api/v1/materials/{self.mat_secret.pk}/star/", headers=h_alice, timeout=10),
            status=404,
            code="NOT_FOUND",
        )

        # 2) SavedFilter CRUD + cross-user 404 isolation + Decision 2 mandatory optimistic lock
        sf = requests.post(
            f"{base}/api/v1/filters/saved/",
            headers=h_alice,
            json={"name": "Agent Filter", "query_string": "q=Primary&type=txt"},
            timeout=10,
        )
        self.assertEqual(sf.status_code, 201)
        sf_id = sf.json()["id"]
        sf_tok = sf.json()["version_token"]
        _assert_error(
            self,
            requests.patch(f"{base}/api/v1/filters/saved/{sf_id}/", headers=h_bob, json={"name": "Stolen"}, timeout=10),
            status=404,
            code="NOT_FOUND",
        )
        err_sf_missing = _assert_error(
            self,
            requests.patch(
                f"{base}/api/v1/filters/saved/{sf_id}/",
                headers=h_alice,
                json={"name": "Missing Lock"},
                timeout=10,
            ),
            status=409,
            code="CONFLICT_OPTIMISTIC_LOCK",
        )
        self.assertEqual(err_sf_missing["error"]["details"]["latest"]["version_token"], sf_tok)
        _assert_error(
            self,
            requests.patch(
                f"{base}/api/v1/filters/saved/{sf_id}/",
                headers=h_alice,
                json={"name": "Stale Lock", "expected_updated_at": "0"},
                timeout=10,
            ),
            status=409,
            code="CONFLICT_OPTIMISTIC_LOCK",
        )
        sf_upd = requests.patch(
            f"{base}/api/v1/filters/saved/{sf_id}/",
            headers=h_alice,
            json={"name": "Agent Filter v2", "expected_updated_at": sf_tok},
            timeout=10,
        )
        self.assertEqual(sf_upd.status_code, 200)
        self.assertNotEqual(sf_upd.json()["version_token"], sf_tok)
        self.assertEqual(
            requests.delete(f"{base}/api/v1/filters/saved/{sf_id}/", headers=h_alice, timeout=10).status_code, 200
        )

        # 3) Version-bound MaterialAnnotation CRUD + Decision 2 mandatory optimistic lock
        ann = requests.post(
            f"{base}/api/v1/materials/{self.mat1.pk}/annotations/",
            headers=h_alice,
            json={"body": "Initial v1 note", "version_id": self.mat1_v1.pk},
            timeout=10,
        )
        self.assertEqual(ann.status_code, 201)
        ann_id = ann.json()["id"]
        ann_tok = ann.json()["version_token"]
        self.assertEqual(ann.json()["version_number"], 1)

        # Cross-material version mismatch -> 404 NOT_FOUND (prevents cross-material version existence oracle)
        _assert_error(
            self,
            requests.post(
                f"{base}/api/v1/materials/{self.mat2.pk}/annotations/",
                headers=h_alice,
                json={"body": "Mismatch", "version_id": self.mat1_v1.pk},
                timeout=10,
            ),
            status=404,
            code="NOT_FOUND",
        )
        err_ann_missing = _assert_error(
            self,
            requests.patch(
                f"{base}/api/v1/annotations/{ann_id}/",
                headers=h_alice,
                json={"body": "Missing Lock"},
                timeout=10,
            ),
            status=409,
            code="CONFLICT_OPTIMISTIC_LOCK",
        )
        self.assertEqual(err_ann_missing["error"]["details"]["latest"]["version_token"], ann_tok)
        _assert_error(
            self,
            requests.patch(
                f"{base}/api/v1/annotations/{ann_id}/",
                headers=h_alice,
                json={"body": "Stale Lock", "expected_updated_at": "0"},
                timeout=10,
            ),
            status=409,
            code="CONFLICT_OPTIMISTIC_LOCK",
        )
        ann_upd = requests.patch(
            f"{base}/api/v1/annotations/{ann_id}/",
            headers=h_alice,
            json={"body": "Edited v1 note", "expected_updated_at": ann_tok},
            timeout=10,
        )
        self.assertEqual(ann_upd.status_code, 200)
        self.assertNotEqual(ann_upd.json()["version_token"], ann_tok)
        self.assertEqual(
            requests.delete(f"{base}/api/v1/annotations/{ann_id}/", headers=h_alice, timeout=10).status_code, 200
        )

        # 4) Bidirectional MaterialRelation add/remove + self-loop 400 + unauthorized target 404
        _assert_error(
            self,
            requests.post(
                f"{base}/api/v1/materials/{self.mat1.pk}/relations/",
                headers=h_alice,
                json={"target_material_id": self.mat1.pk, "relation_type": "related"},
                timeout=10,
            ),
            status=400,
            code="VALIDATION_ERROR",
        )
        _assert_error(
            self,
            requests.post(
                f"{base}/api/v1/materials/{self.mat1.pk}/relations/",
                headers=h_alice,
                json={"target_material_id": self.mat_secret.pk, "relation_type": "related"},
                timeout=10,
            ),
            status=404,
            code="NOT_FOUND",
        )
        rel = requests.post(
            f"{base}/api/v1/materials/{self.mat1.pk}/relations/",
            headers=h_alice,
            json={"target_material_id": self.mat2.pk, "relation_type": "paper_dataset"},
            timeout=10,
        )
        self.assertIn(rel.status_code, (200, 201))
        rel_id = rel.json()["relation"]["id"]
        # Visible from the reverse direction (mat2) too
        rel_rev = requests.get(f"{base}/api/v1/materials/{self.mat2.pk}/relations/", headers=h_alice, timeout=10)
        self.assertEqual(rel_rev.status_code, 200)
        self.assertIn("Primary Paper", rel_rev.text)
        self.assertEqual(
            requests.delete(
                f"{base}/api/v1/materials/{self.mat1.pk}/relations/{rel_id}/", headers=h_alice, timeout=10
            ).status_code,
            200,
        )

        # 5) BibTeX import dry_run + commit + duplicate warning
        bib_text = make_bibtex_str(
            title="Agent BibTeX Discovery",
            author="Alice Chen and Bob Lin",
            year="2026",
            journal="Nature Photonics",
            doi="10.1038/s41566-026-0001",
        )
        bib_dry = requests.post(
            f"{base}/api/v1/publications/import-bib/",
            headers=h_alice,
            json={"bibtex": bib_text, "group_ids": [self.grp.pk], "dry_run": True},
            timeout=10,
        )
        self.assertEqual(bib_dry.status_code, 200)
        self.assertTrue(bib_dry.json().get("dry_run"))
        self.assertFalse(Material.objects.filter(title="Agent BibTeX Discovery").exists())

        bib_commit = requests.post(
            f"{base}/api/v1/publications/import-bib/",
            headers=h_alice,
            json={"bibtex": bib_text, "group_ids": [self.grp.pk], "dry_run": False},
            timeout=10,
        )
        self.assertIn(bib_commit.status_code, (200, 201))
        self.assertTrue(Material.objects.filter(title="Agent BibTeX Discovery").exists())

        # Second dry_run on same BibTeX warns about duplicate DOI/title
        bib_dup_dry = requests.post(
            f"{base}/api/v1/publications/import-bib/",
            headers=h_alice,
            json={"bibtex": bib_text, "group_ids": [self.grp.pk], "dry_run": True},
            timeout=10,
        )
        self.assertEqual(bib_dup_dry.status_code, 200)
        self.assertIn("duplicate", bib_dup_dry.text.lower())

    def test_tier1_and_tier2_soft_delete_restore_and_no_hard_purge(self) -> None:
        from library.models import Folder, Material

        base = self.server.base_url
        h_del = {"Authorization": f"Bearer {self.alice_tok}"}
        h_rw = {"Authorization": f"Bearer {self.alice_rw_only}"}

        fld = SeedFactory.create_folder(self.grp, "Trashable Folder", created_by=self.alice)
        mat, _ = SeedFactory.create_material_with_version(
            title="Trashable File", uploaded_by=self.alice, groups=[self.grp], folder=fld, file_name="trash.txt"
        )

        # Insufficient scope (no delete) -> 403 SCOPE_INSUFFICIENT
        _assert_error(
            self,
            requests.delete(f"{base}/api/v1/materials/{mat.pk}/", headers=h_rw, timeout=10),
            status=403,
            code="SCOPE_INSUFFICIENT",
        )
        _assert_error(
            self,
            requests.post(f"{base}/api/v1/materials/{mat.pk}/restore/", headers=h_rw, timeout=10),
            status=403,
            code="SCOPE_INSUFFICIENT",
        )

        # Soft-delete material (even with ?purge=1, Hard Purge is forbidden — row MUST survive in DB!)
        del_m = requests.delete(f"{base}/api/v1/materials/{mat.pk}/?purge=1", headers=h_del, timeout=10)
        self.assertEqual(del_m.status_code, 200)
        self.assertTrue(Material.objects.filter(pk=mat.pk).exists(), "Material must NEVER be hard-purged via Agent API")
        _assert_error(
            self,
            requests.get(f"{base}/api/v1/materials/{mat.pk}/", headers=h_del, timeout=10),
            status=404,
            code="NOT_FOUND",
        )

        # Restore material
        res_m = requests.post(f"{base}/api/v1/materials/{mat.pk}/restore/", headers=h_del, timeout=10)
        self.assertEqual(res_m.status_code, 200)
        self.assertEqual(requests.get(f"{base}/api/v1/materials/{mat.pk}/", headers=h_del, timeout=10).status_code, 200)

        # Soft-delete folder + restore folder
        del_f = requests.delete(f"{base}/api/v1/folders/{fld.pk}/", headers=h_del, timeout=10)
        self.assertEqual(del_f.status_code, 200)
        self.assertTrue(Folder.objects.filter(pk=fld.pk).exists())
        res_f = requests.post(f"{base}/api/v1/folders/{fld.pk}/restore/", headers=h_del, timeout=10)
        self.assertEqual(res_f.status_code, 200)

        # Any candidate Hard Purge endpoint MUST return 404 (not exposed to Agent API)
        for purge_method, purge_path in (
            ("GET", "/api/v1/recycle-bin/"),
            ("POST", "/api/v1/recycle-bin/purge/"),
            ("DELETE", f"/api/v1/materials/{mat.pk}/purge/"),
            ("DELETE", f"/api/v1/folders/{fld.pk}/purge/"),
        ):
            r_purge = requests.request(purge_method, f"{base}{purge_path}", headers=h_del, timeout=10)
            self.assertEqual(r_purge.status_code, 404, f"Hard purge route {purge_path} must not exist")

    def test_tier4_collaborative_reorg_and_optimistic_lock_recovery(self) -> None:
        from library.models import AuditLog

        base = self.server.base_url
        h_alice = {"Authorization": f"Bearer {self.alice_tok}"}
        h_bob = {"Authorization": f"Bearer {self.bob_tok}"}
        curator = SeedFactory.create_user(
            "collab_curator", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False
        )
        self.grp.members.add(curator)
        curator_tok = _create_pat_via_ui(self.server, curator.username, name="Curator Collab")
        h_curator = {"Authorization": f"Bearer {curator_tok}"}

        dest_fld = requests.post(
            f"{base}/api/v1/projects/{self.grp.pk}/folders/",
            headers=h_alice,
            json={"name": "Curated 2026"},
            timeout=10,
        ).json()
        target, _ = SeedFactory.create_material_with_version(
            title="Shared Draft v1", uploaded_by=self.alice, groups=[self.grp], file_name="shared.txt"
        )
        companion, _ = SeedFactory.create_material_with_version(
            title="Shared Code Repo", uploaded_by=self.bob, groups=[self.grp], file_name="code.txt"
        )

        # Alice and Curator fetch initial snapshots
        alice_snap = requests.get(f"{base}/api/v1/materials/{target.pk}/", headers=h_alice, timeout=10).json()
        curator_snap = requests.get(f"{base}/api/v1/materials/{target.pk}/", headers=h_curator, timeout=10).json()
        curator_comp = requests.get(f"{base}/api/v1/materials/{companion.pk}/", headers=h_curator, timeout=10).json()

        # Alice edits first
        alice_edit = requests.patch(
            f"{base}/api/v1/materials/{target.pk}/",
            headers=h_alice,
            json={"expected_updated_at": alice_snap["version_token"], "title": "Shared Draft Curated"},
            timeout=10,
        )
        self.assertEqual(alice_edit.status_code, 200)

        # Non-owner non-staff Bob cannot modify Alice's material -> 403 PERMISSION_DENIED
        bob_forbidden = requests.patch(
            f"{base}/api/v1/materials/{target.pk}/",
            headers=h_bob,
            json={"expected_updated_at": alice_edit.json()["version_token"], "tags": "bob-tag"},
            timeout=10,
        )
        _assert_error(self, bob_forbidden, status=403, code="PERMISSION_DENIED")

        # Authorized staff curator attempts stale PATCH -> 409 CONFLICT_OPTIMISTIC_LOCK with latest snapshot
        curator_stale = requests.patch(
            f"{base}/api/v1/materials/{target.pk}/",
            headers=h_curator,
            json={"expected_updated_at": curator_snap["version_token"], "tags": "curator-tag"},
            timeout=10,
        )
        conflict_body = _assert_error(self, curator_stale, status=409, code="CONFLICT_OPTIMISTIC_LOCK")
        fresh_token = conflict_body["error"]["details"]["latest"]["version_token"]

        # Curator recovers using latest version_token -> batch-organize dry_run -> atomic commit -> link companion
        dry = requests.post(
            f"{base}/api/v1/materials/batch-organize/",
            headers=h_curator,
            json={
                "dry_run": True,
                "operations": {
                    "folder_id": dest_fld["id"],
                    "add_tags": ["curated"],
                },
                "items": [
                    {"material_id": target.pk, "expected_updated_at": fresh_token},
                    {"material_id": companion.pk, "expected_updated_at": curator_comp["version_token"]},
                ],
            },
            timeout=10,
        )
        self.assertEqual(dry.status_code, 200)
        commit = requests.post(
            f"{base}/api/v1/materials/batch-organize/",
            headers=h_curator,
            json={
                "dry_run": False,
                "operations": {
                    "folder_id": dest_fld["id"],
                    "add_tags": ["curated"],
                },
                "items": [
                    {"material_id": target.pk, "expected_updated_at": fresh_token},
                    {"material_id": companion.pk, "expected_updated_at": curator_comp["version_token"]},
                ],
            },
            timeout=10,
        )
        self.assertEqual(commit.status_code, 200)

        rel = requests.post(
            f"{base}/api/v1/materials/{target.pk}/relations/",
            headers=h_curator,
            json={"target_material_id": companion.pk, "relation_type": "paper_code"},
            timeout=10,
        )
        self.assertIn(rel.status_code, (200, 201))

        # Audit attribution confirms both Alice and Curator actions recorded with agent_api source
        self.assertTrue(AuditLog.objects.filter(actor=self.alice, details__source="agent_api").exists())
        self.assertTrue(AuditLog.objects.filter(actor=curator, details__source="agent_api").exists())

    def test_tier5_multipart_parser_limits_malformed_and_null_byte_rejection(self) -> None:
        base = self.server.base_url
        h_alice = {"Authorization": f"Bearer {self.alice_tok}"}

        # 1) NUL bytes rejected across multipart upload fields and metadata JSON
        nul_cases = [
            ("title", {"group_ids": str(self.grp.pk), "title": "Bad\x00Title"}),
            ("description", {"group_ids": str(self.grp.pk), "description": "Bad\x00Desc"}),
            ("tags", {"group_ids": str(self.grp.pk), "tags": "alpha,bad\x00tag"}),
            ("metadata", {"group_ids": str(self.grp.pk), "metadata": json.dumps({"nested": ["bad\x00val"]})}),
        ]
        for expected_field, form_data in nul_cases:
            r_nul = requests.post(
                f"{base}/api/v1/materials/upload/",
                headers=h_alice,
                data=form_data,
                files={"files": ("ok.txt", b"clean content", "text/plain")},
                timeout=10,
            )
            err = _assert_error(self, r_nul, status=400, code="VALIDATION_ERROR")
            self.assertEqual(err["error"]["details"].get("reason"), "null_byte")
            self.assertEqual(err["error"]["details"].get("field"), expected_field)

        # 2) Malformed multipart body returns 400 VALIDATION_ERROR JSON (never 500)
        for endpoint in ("/api/v1/materials/upload/", "/api/v1/publications/import-bib/"):
            r_bad_mp = requests.post(
                f"{base}{endpoint}",
                headers={**h_alice, "Content-Type": "multipart/form-data; boundary="},
                data=b"--broken-multipart",
                timeout=10,
            )
            err_mp = _assert_error(self, r_bad_mp, status=400, code="VALIDATION_ERROR")
            self.assertEqual(err_mp["error"]["details"].get("reason"), "invalid_multipart")

        # 3) Non-file multipart field exceeding Django DATA_UPLOAD_MAX_MEMORY_SIZE returns 413 PAYLOAD_TOO_LARGE
        r_big_field = requests.post(
            f"{base}/api/v1/materials/upload/",
            headers=h_alice,
            data={"group_ids": str(self.grp.pk), "title": "A" * (3 * 1024 * 1024)},
            files={"files": ("small.txt", b"small", "text/plain")},
            timeout=15,
        )
        err_big = _assert_error(self, r_big_field, status=413, code="PAYLOAD_TOO_LARGE")
        self.assertEqual(err_big["error"]["details"].get("reason"), "request_data_too_big")

        # 4) DATA_UPLOAD_MAX_NUMBER_FILES and DATA_UPLOAD_MAX_NUMBER_FIELDS return 413 JSON (never 500)
        debug_flag = os.environ.get("DJANGO_DEBUG", "0") == "1"
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={
                "DATA_UPLOAD_MAX_NUMBER_FILES": "2",
                "DATA_UPLOAD_MAX_NUMBER_FIELDS": "2",
            },
        ) as limit_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    limit_srv,
                    """
import json
from library.models import PersonalAccessToken
u = SeedFactory.create_user("mp_limit_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
g = SeedFactory.create_group("MP Limit Group", members=[u], created_by=u)
_, raw_tok = PersonalAccessToken.create_token(user=u, name="MP Limit Token", scopes=["read", "write"])
print(json.dumps({"username": u.username, "group_id": g.pk, "token": raw_tok}))
""",
                )
            )
            h_lim = {"Authorization": f"Bearer {seeded['token']}"}

            r_many_files = requests.post(
                f"{limit_srv.base_url}/api/v1/materials/upload/",
                headers=h_lim,
                data={"group_ids": str(seeded["group_id"])},
                files=[
                    ("files", ("a.txt", b"a", "text/plain")),
                    ("files", ("b.txt", b"b", "text/plain")),
                    ("files", ("c.txt", b"c", "text/plain")),
                ],
                timeout=10,
            )
            err_files = _assert_error(self, r_many_files, status=413, code="PAYLOAD_TOO_LARGE")
            self.assertEqual(err_files["error"]["details"].get("reason"), "too_many_files")

            r_many_fields = requests.post(
                f"{limit_srv.base_url}/api/v1/materials/upload/",
                headers=h_lim,
                data={
                    "group_ids": str(seeded["group_id"]),
                    "title": "F1",
                    "description": "F2",
                    "tags": "F3",
                },
                files={"files": ("a.txt", b"a", "text/plain")},
                timeout=10,
            )
            err_fields = _assert_error(self, r_many_fields, status=413, code="PAYLOAD_TOO_LARGE")
            self.assertEqual(err_fields["error"]["details"].get("reason"), "too_many_fields")

        # 5) Empty multipart on star/ succeeds (200); non-empty multipart/form-data on JSON endpoints returns 400 VALIDATION_ERROR (never 500)
        r_star_empty_mp = requests.post(
            f"{base}/api/v1/materials/{self.mat1.pk}/star/",
            headers={**h_alice, "Content-Type": "multipart/form-data; boundary=emptyboundary123"},
            data=b"--emptyboundary123--\r\n",
            timeout=10,
        )
        self.assertEqual(r_star_empty_mp.status_code, 200)
        self.assertTrue(r_star_empty_mp.json()["starred"])

        r_star_mp = requests.post(
            f"{base}/api/v1/materials/{self.mat1.pk}/star/",
            headers=h_alice,
            data={"foo": "bar"},
            files={"file": ("extra.txt", b"extra", "text/plain")},
            timeout=10,
        )
        err_star_mp = _assert_error(self, r_star_mp, status=400, code="VALIDATION_ERROR")
        self.assertEqual(err_star_mp["error"]["details"].get("reason"), "invalid_content_type")

        r_delete_mp = requests.delete(
            f"{base}/api/v1/materials/{self.mat1.pk}/",
            headers=h_alice,
            files={"file": ("extra.txt", b"extra", "text/plain")},
            timeout=10,
        )
        err_delete_mp = _assert_error(self, r_delete_mp, status=400, code="VALIDATION_ERROR")
        self.assertEqual(err_delete_mp["error"]["details"].get("reason"), "invalid_content_type")

        r_check_mp = requests.post(
            f"{base}/api/v1/materials/check-hash/",
            headers=h_alice,
            files={"file": ("extra.txt", b"extra", "text/plain")},
            timeout=10,
        )
        err_check_mp = _assert_error(self, r_check_mp, status=400, code="VALIDATION_ERROR")
        self.assertEqual(err_check_mp["error"]["details"].get("reason"), "invalid_content_type")

        r_batch_mp = requests.post(
            f"{base}/api/v1/materials/batch-organize/",
            headers=h_alice,
            files={"file": ("extra.txt", b"extra", "text/plain")},
            timeout=10,
        )
        err_batch_mp = _assert_error(self, r_batch_mp, status=400, code="VALIDATION_ERROR")
        self.assertEqual(err_batch_mp["error"]["details"].get("reason"), "invalid_content_type")

        r_patch_mp = requests.patch(
            f"{base}/api/v1/materials/{self.mat1.pk}/",
            headers=h_alice,
            files={"file": ("extra.txt", b"extra", "text/plain")},
            timeout=10,
        )
        err_patch_mp = _assert_error(self, r_patch_mp, status=400, code="VALIDATION_ERROR")
        self.assertEqual(err_patch_mp["error"]["details"].get("reason"), "invalid_content_type")

        fld_mp = SeedFactory.create_folder(self.grp, "MP Restore Folder", created_by=self.alice)
        self.assertEqual(
            requests.delete(f"{base}/api/v1/folders/{fld_mp.pk}/", headers=h_alice, timeout=10).status_code,
            200,
        )
        r_frestore_mp = requests.post(
            f"{base}/api/v1/folders/{fld_mp.pk}/restore/",
            headers=h_alice,
            files={"file": ("extra.txt", b"extra", "text/plain")},
            timeout=10,
        )
        err_frestore_mp = _assert_error(self, r_frestore_mp, status=400, code="VALIDATION_ERROR")
        self.assertEqual(err_frestore_mp["error"]["details"].get("reason"), "invalid_content_type")

        mat_mp, _ = SeedFactory.create_material_with_version(
            title="MP Restore Mat",
            uploaded_by=self.alice,
            groups=[self.grp],
            file_name="mp_restore.txt",
        )
        self.assertEqual(
            requests.delete(f"{base}/api/v1/materials/{mat_mp.pk}/", headers=h_alice, timeout=10).status_code,
            200,
        )
        r_mrestore_mp = requests.post(
            f"{base}/api/v1/materials/{mat_mp.pk}/restore/",
            headers=h_alice,
            files={"file": ("extra.txt", b"extra", "text/plain")},
            timeout=10,
        )
        self.assertEqual(r_mrestore_mp.status_code, 200)

    def test_tier5_patch_publication_journal_id_switch_and_clear_without_journal_name(self) -> None:
        base = self.server.base_url
        h_alice = {"Authorization": f"Bearer {self.alice_tok}"}

        j1 = SeedFactory.create_journal("E2E Journal Alpha", abbreviation="EJA", is_active=True)
        j2 = SeedFactory.create_journal("E2E Journal Beta", abbreviation="EJB", is_active=True)
        pub_mat, _ = SeedFactory.create_material_with_version(
            title="E2E Journal Switch Paper",
            uploaded_by=self.alice,
            groups=[self.grp],
            folder=self.folder_root,
            record_type="publication",
            file_name="journal_switch.txt",
            file_bytes=make_text_bytes("Journal switch content"),
            extracted_text="Journal switch content",
            pub_kwargs={
                "authors": "Alice Researcher",
                "publication_year": 2025,
                "journal": j1,
                "journal_name": j1.name,
            },
        )
        detail = requests.get(f"{base}/api/v1/materials/{pub_mat.pk}/", headers=h_alice, timeout=10).json()

        # 1) Switch journal_id J1 -> J2 without supplying journal_name
        r_switch = requests.patch(
            f"{base}/api/v1/materials/{pub_mat.pk}/",
            headers=h_alice,
            json={
                "expected_updated_at": detail["version_token"],
                "publication": {"journal_id": j2.pk},
            },
            timeout=10,
        )
        self.assertEqual(r_switch.status_code, 200, r_switch.text)
        switched = r_switch.json()
        self.assertEqual(switched["publication"]["journal_id"], j2.pk)
        self.assertEqual(switched["publication"]["journal_name"], "E2E Journal Beta")
        self.assertIn("E2E Journal Beta", switched["citations"]["bibtex"])
        self.assertIn("E2E Journal Beta", switched["citations"]["gbt7714"])
        self.assertIn("E2E Journal Beta", switched["citations"]["apa"])
        self.assertNotIn("E2E Journal Alpha", switched["citations"]["bibtex"])

        # 2) Clear journal_id to null without supplying journal_name
        r_clear = requests.patch(
            f"{base}/api/v1/materials/{pub_mat.pk}/",
            headers=h_alice,
            json={
                "expected_updated_at": switched["version_token"],
                "publication": {"journal_id": None},
            },
            timeout=10,
        )
        self.assertEqual(r_clear.status_code, 200, r_clear.text)
        cleared = r_clear.json()
        self.assertIsNone(cleared["publication"]["journal_id"])
        self.assertEqual(cleared["publication"]["journal_name"], "")
        self.assertNotIn("E2E Journal Beta", cleared["citations"]["bibtex"])
        self.assertNotIn("journal = {", cleared["citations"]["bibtex"])

        reloaded = requests.get(f"{base}/api/v1/materials/{pub_mat.pk}/", headers=h_alice, timeout=10).json()
        self.assertIsNone(reloaded["publication"]["journal_id"])
        self.assertEqual(reloaded["publication"]["journal_name"], "")
        self.assertNotIn("E2E Journal Beta", reloaded["citations"]["bibtex"])


if __name__ == "__main__":
    unittest.main()
